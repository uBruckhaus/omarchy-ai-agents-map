import 'dart:convert';
import 'dart:io';
import 'package:path/path.dart' as p;
import 'posix_ffi.dart';
import 'tuning_temperature.dart';

/// Last run per provider. Store sensor readings and a display name only,
/// never worker requests, paths, prompts, error text or generated content.
final class TuningMonitor {
  TuningMonitor({this.stateDir, this.sample = readTuningSensors, this.tooHot});
  final String? stateDir;
  final TuningSample Function() sample;
  final bool Function()? tooHot;
  static const maxSamples = 2048;
  static const _states = {
    'running',
    'done',
    'skipped',
    'partial',
    'failed',
    'stopped',
    'thermal',
    'refused',
  };
  static const _metrics = {
    'cpu_c',
    'gpu_c',
    'gpu_busy_percent',
    'hotspot_c',
    'vram_c',
    'vram_total',
    'vram_used',
    'power_w',
  };

  final _runs = <String, _Run>{};
  _Run? _active;

  /// Only called by the single-measurement worker. Includes a preflight
  /// reading and an immediate checkpoint in case the machine shuts down.
  bool begin(String key, Object? model) {
    final run = _active = _Run(key, _displayName(model));
    _runs[key] = run;
    final hot = sampleNow();
    if (hot) {
      finish('thermal');
    } else {
      _save(run);
    }
    return hot;
  }

  bool _hasTemperatures = false;
  bool get hasTemperatures => _hasTemperatures;

  // Read before releasing the measurement lock, so a later job for the
  // same provider can never supply temperatures for an earlier draft.
  Map<String, num> get peakTemperatures {
    final peaks = <String, num>{};
    for (final sample in _active?.history ?? const <Map<String, dynamic>>[]) {
      for (final key in const ['cpu_c', 'gpu_c', 'hotspot_c', 'vram_c']) {
        final n = sample[key];
        if (n is num && n.isFinite && n > (peaks[key] ?? 0)) peaks[key] = n;
      }
    }
    return peaks;
  }

  bool sampleNow() {
    final run = _active!;
    final reading = sample();
    bool valid(String key) {
      final value = reading.readings[key];
      return value is num && value.isFinite && value > 0;
    }

    _hasTemperatures = valid('cpu_c') && (valid('gpu_c') || valid('hotspot_c'));
    run.add(reading.readings);
    final hot = tooHot?.call() ?? reading.hot;
    // Keep filesystem flushes out of the one-second thermal check. A
    // stopped or failed test is checkpointed immediately in finish().
    if (!hot && ++run.ticks % 10 == 0) _save(run);
    return hot;
  }

  void finish(String state) {
    final run = _active!;
    _active = null;
    run.state = state;
    if (state != 'thermal') run.add(sample().readings);
    _save(run);
  }

  Map<String, dynamic> snapshot(String key) {
    if (!RegExp(r'^[a-z0-9][a-z0-9_-]{0,63}$').hasMatch(key)) {
      throw const FormatException('Invalid provider');
    }
    final run = _runs[key] ?? _load(key);
    return {
      'current': sample().readings,
      'model': run?.model ?? '',
      'state': run?.state ?? 'idle',
      'history': run == null ? const [] : List.of(run.history),
    };
  }

  static String _displayName(Object? model) {
    if (model is! String || model.contains('://')) return '';
    final name = p.posix.basename(model.replaceAll('\\', '/'));
    return name.length <= 160 && !name.contains(RegExp(r'[\x00-\x1f\x7f?#@]'))
        ? name
        : '';
  }

  String? _path(String key) {
    final dir = stateDir;
    if (!Platform.isLinux ||
        dir == null ||
        !p.isAbsolute(dir) ||
        !RegExp(r'^[a-z0-9][a-z0-9_-]{0,63}$').hasMatch(key)) {
      return null;
    }
    return p.join(dir, 'tuning-monitor-$key.json');
  }

  void _save(_Run run) {
    final path = _path(run.key);
    if (path == null) return;
    try {
      Posix().atomicWrite(
        path,
        utf8.encode(
          jsonEncode({
            'state': run.state,
            'model': run.model,
            'history': run.history,
          }),
        ),
      );
    } on FileSystemException {
      // Telemetry is optional. A read-only disk must never disable the guard.
    }
  }

  _Run? _load(String key) {
    final path = _path(key);
    if (path == null) return null;
    try {
      final posix = Posix();
      final bytes = posix.readChecked(
        path,
        (fd, size) => size <= 512 * 1024 ? posix.readAt(fd, 0, size) : null,
      );
      if (bytes == null) return null;
      final raw = jsonDecode(utf8.decode(bytes));
      if (raw is! Map || !_states.contains(raw['state'])) return null;
      final rows = raw['history'];
      if (rows is! List || rows.length > maxSamples) return null;
      final run = _Run(key, _displayName(raw['model']));
      // A running checkpoint recovered without its owning task is partial.
      run.state = raw['state'] == 'running' ? 'interrupted' : raw['state'];
      for (final row in rows) {
        if (row is! Map) return null;
        final stamp = row['timestamp'];
        if (stamp is! String ||
            stamp.length > 32 ||
            DateTime.tryParse(stamp) == null) {
          return null;
        }
        run.add({
          'timestamp': stamp,
          for (final name in _metrics)
            if (row[name] is num &&
                (row[name] as num).isFinite &&
                (name != 'gpu_busy_percent' ||
                    row[name] is int && row[name] >= 0 && row[name] <= 100))
              name: row[name],
        });
      }
      return run;
    } on FormatException {
      return null;
    }
  }
}

final class _Run {
  _Run(this.key, this.model);
  final String key, model;
  var state = 'running';
  var ticks = 0;
  final history = <Map<String, dynamic>>[];

  void add(Map<String, dynamic> values) {
    if (values.isEmpty) return;
    if (history.length == TuningMonitor.maxSamples) history.removeAt(0);
    history.add(values);
  }
}
