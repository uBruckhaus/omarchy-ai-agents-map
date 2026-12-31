import 'dart:convert';
import 'dart:io';
import 'dart:math' show min;

import 'package:crypto/crypto.dart';

import 'model_guard.dart';
import 'provider_ops.dart' show httpJson, ownPort, portOf;
import 'provider_scans.dart';
import 'read_service.dart';
import 'setup_diagnostics.dart';

/// Resolve the same eligible path as the benchmark worker. A missing, changed,
/// or ambiguous connection must not inherit another comparison's measurement.
Future<Map<String, dynamic>> comparisonEvidence(
  ReadService reads,
  Map candidate,
) async {
  final key = candidate['key'],
      agent = candidate['agent'],
      model = candidate['model'];
  if (!Platform.isLinux ||
      candidate.length != 3 ||
      !benchmarkProviders.contains(key) ||
      !benchmarkAgents.contains(agent) ||
      !validBenchmarkModel(model)) {
    return {};
  }
  try {
    final files = reads.files;
    final setup = await diagnoseSetup(reads, {'agent': agent, 'key': key});
    final matches = (setup['paths'] as List).whereType<Map>().where(
      (row) =>
          row['benchmark'] == true &&
          row['agent'] == agent &&
          row['model'] == model,
    );
    if (matches.length != 1) return {};
    final path = matches.single;
    final scans = ProviderScans(files);
    final runtimes = scans.scan();
    final rt = runtimes.singleWhere((r) => r.key == key && r.installed);
    final port = portOf(rt), uid = files.posix.uid;
    if (!benchmarkPath(path, rt) ||
        !rt.models.contains(model) ||
        !ownPort(port, uid)) {
      return {};
    }

    final app = reads.catalog.scan().singleWhere(
      (a) => a.installed && a.command == agent,
    );
    final command = reads.catalog.resolveProgram(app.adapter);
    if (command == null) return {};
    final binary = File(command).resolveSymbolicLinksSync();
    final signature = files.metadata.signature(binary);
    if (signature == null || !File(binary).existsSync()) return {};

    // Two aliases can point at the same local port and model. Keep the
    // selected alias inside the digest only, never a provider config or URL.
    final info = reads.details.read(app.adapter);
    final binding = info.providers.singleWhere((provider) {
      if (localRuntime(provider, runtimes) != rt) return false;
      final row = setupBinding(files, app.adapter, provider, info);
      final name = row['model'];
      return row['active'] == true &&
          row['endpoint'] == path['endpoint'] &&
          row['agent_ctx'] == path['agent_ctx'] &&
          (name == model ||
              key == 'ollama' &&
                  !name.contains(':') &&
                  !rt.models.contains(name) &&
                  '$name:latest' == model);
    });

    // Include process start ticks to distinguish PID reuse. Never retain argv.
    final processes = <int, int?>{};
    for (final proc in scans.processes()) {
      if (key == 'ollama'
          ? proc.comm != 'ollama' ||
                !proc.argv.skip(1).take(2).contains('serve')
          : proc.comm != 'llama-server' ||
                proc.argv.firstOrNull?.contains('/.lmstudio/') == true) {
        continue;
      }
      final stat =
          files.text('${scans.proc}/${proc.pid}/stat', limit: 4096) ?? '';
      final fields = stat
          .substring(stat.lastIndexOf(')') + 1)
          .trim()
          .split(RegExp(r'\s+'));
      processes[proc.pid] = fields.length > 19
          ? int.tryParse(fields[19])
          : null;
    }
    if (processes.isEmpty) return {};
    final gpu = GpuUsage(files, scans);
    final device = gpu.gpuDir;
    final modelPaths = <String>{};
    if (key == 'llamacpp') {
      final inventory = {
        ...rt.modelFiles,
        if (rt.modelsDir.isNotEmpty)
          ...scans.ggufFiles(files.expand(rt.modelsDir)),
      };
      for (final file in inventory) {
        if (file.toLowerCase().endsWith('.gguf') &&
            ProviderScans.ggufName(file) == model) {
          modelPaths.add(file);
        }
      }
      // A router alias can differ from the GGUF filename.
      if (modelPaths.isEmpty) modelPaths.addAll(rt.modelFiles);
    }
    final identity = <Object?>[
      binary,
      signature,
      app.version,
      binding['id'],
      port,
      for (final pid in processes.keys.toList()..sort()) [pid, processes[pid]],
      if (device != null)
        [
          gpu.gpuSlot,
          for (final name in ['vendor', 'device', 'mem_info_vram_total'])
            files
                .text(
                  '$device/$name',
                  limit: 64,
                  follow: true,
                  portion: 'head',
                  allowRootOwned: true,
                )
                ?.trim(),
        ],
      for (final file in modelPaths.toList()..sort())
        [file, files.metadata.lstatFull(file, follow: true)?.signature],
    ];
    return await comparisonSnapshot(
      rt,
      path,
      identity,
      (route) => httpJson(port, route, uid),
    );
  } on Object {
    // Includes disappearance during the rescan and a provider shutting down.
    return {};
  }
}

int? _positive(Object? value) =>
    value is int && value > 0 && value <= 0x7fffffff ? value : null;

/// Only passive inventory requests. Neither slot data (may include prompts)
/// nor a model-qualified properties request (can wake a router) is safe here.
Future<Map<String, dynamic>> comparisonSnapshot(
  RuntimeRecord rt,
  Map path,
  List<Object?> identity,
  Future<dynamic> Function(String) get,
) async {
  final model = path['model'];
  if (!benchmarkPath(path, rt) || !rt.models.contains(model)) return {};
  final ollama = rt.key == 'ollama';
  final reply = await get(ollama ? '/api/ps' : '/models');
  final rows = reply is Map ? reply[ollama ? 'models' : 'data'] : null;
  if (rows is! List) return {};
  final selected = rows.whereType<Map>().where(
    (row) => row[ollama ? 'name' : 'id'] == model,
  );
  if (selected.length != 1) return {};
  final row = selected.single;
  int? live, slots;
  final runtime = <Object?>[];
  if (ollama) {
    if (row['remote_host'] != null ||
        row['remote_model'] != null ||
        row['size'] is! int ||
        row['size'] <= 0) {
      return {};
    }
    live = _positive(row['context_length']);
    slots = _positive(path['parallel']);
    runtime.addAll([
      row['digest'] is String ? row['digest'] : null,
      row['size'],
    ]);
  } else if (row.containsKey('status')) {
    if (row['status'] is! Map || row['status']['value'] != 'loaded') return {};
    // The setup reader already split total-window presets into per-slot limits.
    live = _positive(path['provider_ctx']);
    slots = _positive(path['parallel']);
    runtime.add('router');
  } else {
    if (rows.length != 1) return {};
    final props = await get('/props');
    if (props is! Map ||
        props['is_sleeping'] == true ||
        props['model_alias'] != null && props['model_alias'] != model ||
        props['default_generation_settings'] is! Map) {
      return {};
    }
    slots = _positive(props['total_slots']);
    if (slots == null) return {};
    // default_generation_settings is the server's per-request configuration.
    live = _positive(props['default_generation_settings']['n_ctx']);
    runtime.addAll([
      'standalone',
      if (props['model_path'] is String) props['model_path'],
    ]);
  }

  // OpenCode can delegate its limit to the provider. Use the same cap as
  // its temporary profile when deciding which document samples will fit.
  final agent = path['agent'] == 'opencode'
      ? benchmarkContext(path)
      : _positive(path['agent_ctx']);
  final trained = _positive(path['trained_ctx']);
  final context = live != null && agent != null && trained != null
      ? min(live, min(agent, trained))
      : null;
  final minimum = _positive(path['agent_min_ctx']);
  if (minimum != null && live != null && live < minimum) return {};
  final fields = [
    rt.key,
    identity,
    runtime,
    live,
    slots,
    for (final field in [
      'agent',
      'model',
      'endpoint',
      'api',
      'agent_ctx',
      'agent_min_ctx',
      'trained_ctx',
      'provider_ctx',
      'parallel',
      'gpu_layers',
      'cache_k',
      'cache_v',
      'reasoning',
      'timeout_s',
      'compression',
      'tools',
    ])
      path[field],
  ];
  return {
    'stamp': sha256.convert(utf8.encode(jsonEncode(fields))).toString(),
    'context': ?context,
    'parallel': ?slots,
  };
}
