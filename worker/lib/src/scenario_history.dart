import 'dart:convert';
import 'dart:io';
import 'package:crypto/crypto.dart';

import 'agent_benchmark.dart' show validBenchmarkRequest;
import 'settings.dart';

const _goals = [
  'balanced',
  'fast',
  'coding',
  'long_context',
  'several_agents',
  'quiet',
  'session',
];
const _advice = {
  'accuracy',
  'tools',
  'agent',
  'provider',
  'context',
  'parallel',
  'cool',
  'keep',
  'incomplete',
};
const _maxBytes = 2 * 1024 * 1024;
final _digest = RegExp(r'^[a-f0-9]{64}$');

bool validScenario(Map p) =>
    p.length == 3 && validBenchmarkRequest({...p, 'goal': 'balanced'});

/// The live stamp includes provider process identity, the selected binding,
/// model, CLI and GPU. A restart is deliberately treated as a new setup.
String? scenarioStamp(Map facts) {
  final stamp = facts['stamp'];
  if (stamp is! String || !_digest.hasMatch(stamp)) return null;
  try {
    final boot = File(
      '/proc/sys/kernel/random/boot_id',
    ).readAsStringSync().trim();
    if (boot.isEmpty) return null;
    return sha256.convert(utf8.encode('1:$boot:$stamp')).toString();
  } on FileSystemException {
    return null;
  }
}

Map<String, dynamic> _score(Map input) => {
  for (final key in ['ms', 'first_ms', 'startup_ms', 'input', 'tg'])
    if (input[key] case final num n when n.isFinite && n >= 0) key: n,
  for (final key in ['correct', 'tool', 'error'])
    if (input[key] case final bool value) key: value,
};

/// Explicit allowlist on write and read. Never persist free-form worker
/// fields, generated content, prompt text, paths or endpoint information.
Map<String, dynamic> _scores(Map result) => {
  'advice': _advice.contains(result['advice'])
      ? result['advice']
      : 'incomplete',
  for (final k in ['direct', 'agent_run', 'file_run'])
    if (result[k] case final Map row) k: _score(row),
  if (result['turns'] case final List turns)
    'turns': [for (final row in turns.take(3).whereType<Map>()) _score(row)],
  if (result['documents'] case final List pairs)
    'documents': [
      for (final pair in pairs.take(3).whereType<Map>())
        {
          for (final k in ['direct', 'agent_run'])
            if (pair[k] case final Map row) k: _score(row),
        },
    ],
  if (result['documents_passed'] case final bool passed)
    'documents_passed': passed,
};

class ScenarioHistory {
  ScenarioHistory(this.settings);
  final SettingsStore settings;
  String get _file => '${settings.identity.configDir}/benchmark-history.json';

  String _id(Map p, String goal) => sha256
      .convert(
        utf8.encode(jsonEncode([p['key'], p['agent'], p['model'], goal])),
      )
      .toString();

  // Include the setup and goal in the identifier. Neither the displayed
  // date nor the position in a list identifies a run across windows.
  String _runId(String id, Map row) =>
      sha256.convert(utf8.encode(jsonEncode([id, row]))).toString();

  Map<String, dynamic> _read() {
    if (FileSystemEntity.typeSync(_file, followLinks: false) ==
        FileSystemEntityType.notFound) {
      return {};
    }
    return jsonDecode(utf8.decode(settings.posix.readRegular(_file, _maxBytes)))
        as Map<String, dynamic>;
  }

  Map<String, dynamic> lookup(Map p, String? stamp) {
    final data = _read();
    final entries = <Map<String, dynamic>>[];
    for (final goal in _goals) {
      final key = _id(p, goal);
      final item = data[key];
      if (item is! Map) continue;
      final runs = item['runs'];
      entries.add({
        'goal': goal,
        'note': item['note'] is String ? item['note'] : '',
        'runs': [
          if (runs is List)
            for (final r in runs.take(3).whereType<Map>())
              if (r['at'] is int && r['result'] is Map)
                {
                  'id': _runId(key, r),
                  'at': r['at'],
                  'current': stamp != null && r['stamp'] == stamp,
                  'result': {
                    ...p,
                    'goal': goal,
                    ..._scores(r['result'] as Map),
                  },
                },
        ],
      });
    }
    return {'entries': entries};
  }

  void _update(Map p, {String? note, Map? run}) {
    settings.withConfigLock(() {
      final data = _read();
      final key = _id(p, p['goal'] as String);
      final item = data.remove(key) as Map? ?? {};
      final text = note ?? item['note'] ?? '';
      final old = item['runs'];
      final runs = [?run, if (old is List) ...old.take(run == null ? 3 : 2)];
      if (text != '' || runs.isNotEmpty) {
        data[key] = {'note': text, 'runs': runs};
      }
      // Evict old measurement-only goals first. Never evict a user's note.
      while (data.length > 128) {
        final id = data.keys
            .where((id) => id != key && data[id]['note'] == '')
            .firstOrNull;
        if (id == null) {
          throw const FileSystemException('Scenario history full');
        }
        data.remove(id);
      }
      final bytes = utf8.encode(jsonEncode(data));
      if (bytes.length > _maxBytes) {
        throw const FileSystemException('Scenario history full');
      }
      settings.posix.atomicWrite(_file, bytes);
    });
  }

  bool deleteRuns(Map<String, dynamic> p) {
    final selection = p['ids'];
    if (!validScenario(Map.of(p)..remove('ids')) ||
        selection is! List ||
        selection.isEmpty ||
        selection.length > 21 ||
        !selection.every((id) => id is String && _digest.hasMatch(id)) ||
        selection.toSet().length != selection.length) {
      throw const FormatException('Invalid scenario selection');
    }
    try {
      return settings.withConfigLock(() {
        final data = _read();
        final pending = selection.toSet();
        for (final goal in _goals) {
          final key = _id(p, goal);
          final item = data[key];
          if (item is! Map || item['runs'] is! List) continue;
          final runs = item['runs'] as List;
          runs.removeWhere((r) => r is Map && pending.remove(_runId(key, r)));
          if (runs.isEmpty && (item['note'] ?? '') == '') data.remove(key);
        }
        // A removed or replaced run invalidates the whole selection. Newly
        // completed tests were never confirmed and must always survive.
        if (pending.isNotEmpty) return false;
        final bytes = utf8.encode(jsonEncode(data));
        if (bytes.length > _maxBytes) return false;
        settings.posix.atomicWrite(_file, bytes);
        return true;
      });
    } on Object {
      return false;
    }
  }

  bool saveNote(Map<String, dynamic> p) {
    final note = p['note'];
    if (p.length != 5 ||
        !validBenchmarkRequest(Map.of(p)..remove('note')) ||
        note is! String ||
        note.runes.length > 500 ||
        note.contains('\x00')) {
      throw const FormatException('Invalid scenario note');
    }
    try {
      _update(p, note: note.trim());
      return true;
    } on Object {
      return false;
    }
  }

  /// Called only by the parent on a completed, non-cancelled task.
  Map<String, dynamic> finish(Map p, Map<String, dynamic> result) {
    final stamp = result.remove('_scenarioStamp');
    if (result.containsKey('refused') ||
        !validBenchmarkRequest(p) ||
        result['agent'] != p['agent'] ||
        result['model'] != p['model'] ||
        result['goal'] != p['goal']) {
      return result;
    }
    try {
      _update(
        p,
        run: {
          'at': DateTime.now().millisecondsSinceEpoch,
          if (stamp is String && _digest.hasMatch(stamp)) 'stamp': stamp,
          'result': _scores(result),
        },
      );
    } on Object {
      // Failure to store history must not discard the live measurement.
      result['saved'] = false;
    }
    return result;
  }
}
