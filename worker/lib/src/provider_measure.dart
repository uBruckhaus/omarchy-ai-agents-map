import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;

import 'connect_apply.dart';
import 'context.dart';
import 'llama_tune.dart' show trustedTuneProgram;
import 'model_guard.dart';
import 'model_hub.dart' show boundedOutput;
import 'provider_config.dart';
import 'provider_config_files.dart';
import 'provider_ops.dart';
import 'provider_scans.dart';
import 'scan_files.dart';
import 'strata.dart';
import 'tuning_goals.dart';

const measureKeys = {
  'strata',
  'ollama',
  'jan',
  'lmstudio',
  'koboldcpp',
  'vllm',
};
bool validMeasureRequest(Map params, RuntimeRecord rt) =>
    Platform.isLinux &&
    params.length == 3 &&
    params['key'] == rt.key &&
    rt.installed &&
    measureKeys.contains(rt.key) &&
    params['model'] is String &&
    rt.models.contains(params['model']) &&
    tuningGoals.contains(params['profile']);

const _failed = {'refused': 'Could not verify a local result'};
const _idle = {'refused': 'Use an idle GPU and stop other loaded models first'};
const _load = {
  'refused': 'Start the local server and load the selected model first',
};
const _prompt =
    'Write a long detailed story about a little robot exploring the seaside. Start with Once upon a time.';
typedef LocalCall = Future<dynamic> Function(String path, Map? body);

/// Never accept an endpoint, executable, model path or command from the UI.
Future<Map<String, dynamic>> measureProvider(
  ScanFiles files,
  ProviderScans scans,
  RuntimeRecord rt,
  String name,
  String goal,
) async {
  final gpu = GpuUsage(files, scans);
  if ((await gpu.busy() ?? 0) >= GpuUsage.busyPercent) return _idle;
  if (rt.key == 'strata') {
    if (rt.running) return _idle;
    final strata = StrataFacts(files);
    final binary = strata.binary();
    if (binary == null || !strata.modelIds().contains(name)) return _failed;
    final path = '${strata.installDir}/strata-$name.json';
    return _nativeStrata(binary, path, name, goal);
  }
  final port = portOf(rt);
  if (!rt.running || !ownPort(port, files.posix.uid)) {
    return rt.key == 'ollama'
        ? {'refused': 'Start the local Ollama server first'}
        : _load;
  }
  Future<dynamic> call(String path, Map? body) => httpJson(
    port,
    path,
    files.posix.uid,
    method: body == null ? 'GET' : 'POST',
    body: body,
    timeout: const Duration(minutes: 3),
  );
  if (rt.key == 'ollama') {
    final context = ContextReader(
      files,
      ConfigFiles(files.posix, files.identity.home),
    );
    final file = context.ollamaModelFile(files.expand(rt.modelsDir), name);
    if (file == null ||
        files.credential(File(file).resolveSymbolicLinksSync())) {
      return _failed;
    }
    final facts = await ProviderConfigFiles(
      files,
      ConfigFiles(files.posix, files.identity.home),
    ).collect(rt);
    final hardware = facts['hardware'] as Map;
    final meta = readGguf(file);
    final trained = configInt(
      meta['${meta['general.architecture']}.context_length'],
    );
    // The experiment runs with one model. Global draft checks still
    // account for the full inventory when the user requests a preview.
    final selected = configModel(facts, name);
    if (selected.isEmpty) return _failed;
    final math = ConfigMath({
      ...facts,
      'models': [selected],
    }, name);
    final limit = configInt(math.recommend(goal)['values'][math.id('context')]);
    final available = configInt(hardware['vram_available']);
    if (trained <= 0 || limit <= 0 || available <= reserve) return _failed;
    return measureOllama(
      call,
      name,
      goal,
      trained < limit ? trained : limit,
      available - reserve,
    );
  }
  final loaded = await gpu.loadedModels(rt);
  if (loaded[name.toLowerCase()] != 'loaded') return _load;
  return measureChat(call, name);
}

/// Only compare contexts from a confirmed empty Ollama server. The model
/// must have a local manifest and local weights, never a cloud placeholder.
Future<Map<String, dynamic>> measureOllama(
  LocalCall call,
  String name,
  String goal,
  int limit,
  int budget,
) async {
  final initial = await call('/api/ps', null);
  if (initial is! Map || initial['models'] is! List) return _failed;
  if ((initial['models'] as List).isNotEmpty) return _idle;
  final info = await call('/api/show', {'model': name});
  if (info is! Map ||
      info['remote_model'] != null ||
      info['remote_host'] != null ||
      info['model_info'] is! Map) {
    return _failed;
  }
  final samples = <Map<String, dynamic>>[];
  // Start small. If the upper trial cannot load or fit, work down
  // towards the measured baseline without ever accepting a clamped run.
  final baseline = math.min(limit, minContext);
  var context = baseline;
  var retries = 0;
  bool backOff() {
    if (context <= baseline || retries >= 2) return false;
    context = smallerTrialContext(context, ++retries);
    return context > baseline;
  }

  while (true) {
    final response = await call('/api/generate', {
      'model': name,
      'prompt': _prompt,
      'stream': false,
      'keep_alive': '10s',
      'options': {'num_ctx': context, 'temperature': 0, 'num_predict': 128},
    });
    final active = await call('/api/ps', null);
    final models = active is Map ? active['models'] : null;
    if (models is! List) break;
    if (models.isEmpty && response == null && backOff()) continue;
    if (models.length != 1 || models.single is! Map) break;
    final row = models.single as Map;
    if (row['name'] != name && row['model'] != name) break;
    if (response == null && backOff()) continue;
    if (response is! Map ||
        response['done'] != true ||
        response['model'] != name ||
        '${response['response'] ?? ''}'.trim().isEmpty) {
      break;
    }
    final used = configInt(row['size_vram']), size = configInt(row['size']);
    final count = configInt(response['eval_count']),
        ns = configInt(response['eval_duration']);
    if (used <= 0 || size <= 0 || count < 8 || ns <= 0) break;
    final actual = configInt(row['context_length']);
    if (actual <= 0) break;
    if (actual != context || used > budget) {
      if (backOff()) continue;
      break;
    }
    samples.add({
      'ctx': context,
      'tg': count * 1e9 / ns,
      'gpu': (100 * used / size).round().clamp(0, 100),
    });
    if (context != baseline || limit == baseline) break;
    context = limit;
  }
  if (samples.isEmpty) return _failed;
  var best = samples.first;
  for (final s in samples.skip(1)) {
    final threshold = switch (goal) {
      'fast' => .97,
      'sustained' || 'quiet' => .95,
      'long_context' => 0.0,
      _ => .9,
    };
    if ((s['gpu'] >= best['gpu'] || goal == 'long_context') &&
        s['tg'] >= best['tg'] * threshold) {
      best = s;
    }
  }
  return {'model': name, 'samples': samples, 'recommended': best['ctx']};
}

/// Compare a short request with a longer prefill. Existing service, model and
/// cache stay under the provider's control. Never infer a context from speed.
Future<Map<String, dynamic>> measureChat(LocalCall call, String name) async {
  final samples = <Map<String, dynamic>>[];
  for (final n in [0, 96]) {
    final clock = Stopwatch()..start();
    final r = await call('/v1/chat/completions', {
      'model': name,
      'messages': [
        {
          'role': 'user',
          'content': '${'The robot walked along the beach. ' * n}$_prompt',
        },
      ],
      'temperature': 0,
      'stream': false,
      'max_tokens': 128,
    });
    final elapsed = clock.elapsedMicroseconds;
    if (r is! Map ||
        r['usage'] is! Map ||
        r['choices'] is! List ||
        (r['choices'] as List).isEmpty ||
        r['choices'][0] is! Map) {
      return _failed;
    }
    final msg = r['choices'][0]['message'];
    final count = configInt(r['usage']['completion_tokens']);
    if (msg is! Map ||
        msg['content'] is! String ||
        (msg['content'] as String).trim().isEmpty ||
        count < 1 ||
        elapsed < 1) {
      return _failed;
    }
    samples.add({
      'input': configInt(r['usage']['prompt_tokens']),
      'tg': count * 1e6 / elapsed,
    });
  }
  return {'model': name, 'samples': samples};
}

Map<String, dynamic> strataResult(Map raw, String name) {
  final result = raw['result'];
  if (raw['ok'] != true ||
      result is! Map ||
      !const {'improved', 'default_confirmed'}.contains(result['outcome']) ||
      result['preset'] != null) {
    return _failed;
  }
  final samples = <Map<String, dynamic>>[];
  for (final key in ['base', if (result['outcome'] == 'improved') 'chosen']) {
    final r = result[key];
    final speed = r is Map ? r['decode_tok_s'] : null;
    if (speed is! num || !speed.isFinite || speed <= 0) return _failed;
    samples.add({'tg': speed});
  }
  return {
    'model': name,
    'samples': samples,
    'improved': result['outcome'] == 'improved',
  };
}

Future<Map<String, dynamic>> _nativeStrata(
  String binary,
  String path,
  String name,
  String goal,
) async {
  // Recheck the resolved path after reading the model inventory.
  if (!trustedTuneProgram(binary)) return _failed;
  final (bytes, ok) = await boundedOutput(
    [
      binary,
      'tune',
      'auto',
      path,
      '--mode',
      'quick',
      '--time',
      '20',
      '--goal',
      goal == 'long_context' || goal == 'sustained' || goal == 'quiet'
          ? 'room'
          : 'speed',
      '--use',
      goal == 'long_context' || goal == 'coding' ? 'coding' : 'chat',
      '--no-save',
      '--output',
      'json',
    ],
    timeout: const Duration(minutes: 30),
    maxBytes: 1024 * 1024,
    stopOnWorkerExit: true,
  );
  if (!ok) return _failed;
  try {
    final raw = jsonDecode(utf8.decode(bytes));
    return raw is Map ? strataResult(raw, name) : _failed;
  } on FormatException {
    return _failed;
  }
}
