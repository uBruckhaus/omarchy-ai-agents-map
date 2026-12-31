import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'package:path/path.dart' as p;
import 'package:crypto/crypto.dart';
import 'draft_workload.dart';

bool needsServerProbe(String path, Map<String, String> have) =>
    RegExp(r'-\d{5}-of-\d{5}\.gguf$').hasMatch(path) ||
    [
      'ple',
      'shard',
      'override-tensor',
      'spec-type',
      'spec-draft-model',
      'mmproj',
    ].any((key) => (have[key] ?? '').isNotEmpty);

/// A single direct model, never a router. Forward only known inference flags.
/// In particular a preset must never supply a listener, tool or remote model.
List<String> probeOptions(Map<String, String> have) {
  final args = <String>[];
  for (final key in ['ple', 'shard', 'mmproj', 'spec-draft-model']) {
    final path = have[key];
    if (path == null || path.isEmpty) continue;
    for (final item in path.split(',')) {
      if (!p.isAbsolute(item) || !FileSystemEntity.isFileSync(item)) {
        throw const FormatException('Missing local model component');
      }
    }
    args.addAll(['--$key', path]);
  }
  for (final key in [
    'load-mode',
    'lazy-mode',
    'override-tensor',
    'threads',
    'threads-batch',
    'spec-type',
    'spec-draft-n-max',
    'spec-draft-n-min',
    'spec-draft-ngl',
    'cache-reuse',
    'device',
    'split-mode',
    'tensor-split',
    'main-gpu',
  ]) {
    final value = have[key];
    if (value == null || value.isEmpty) continue;
    if (value.startsWith('--') || value.contains('\n')) {
      throw const FormatException('Invalid inference setting');
    }
    args.addAll(['--$key', value]);
  }
  if (const {'off', '0', 'false'}.contains(have['mmproj-offload'])) {
    args.add('--no-mmproj-offload');
  }
  final layers = have['n-gpu-layers'] ?? have['gpu-layers'] ?? 'all';
  if (!RegExp(r'^(all|auto|-1|[0-9]+)$').hasMatch(layers)) {
    throw const FormatException('Invalid GPU layer count');
  }
  args.addAll(['--gpu-layers', layers]);
  return args;
}

/// Match the defaults written by ContextReader.llamaSizedText.
({String cacheK, String cacheV, String flash, int batch, int physical})
probeSettings(Map<String, String> have) {
  String setting(String key, String fallback) {
    final value = have[key] ?? '';
    return value.isEmpty ? fallback : value;
  }

  final batch = (int.tryParse(setting('batch-size', '')) ?? 2048).clamp(
    1,
    8192,
  );
  return (
    cacheK: setting('cache-type-k', 'q8_0'),
    cacheV: setting('cache-type-v', 'q8_0'),
    flash: setting('flash-attn', 'on'),
    batch: batch,
    physical: (int.tryParse(setting('ubatch-size', '')) ?? 1024).clamp(
      1,
      batch,
    ),
  );
}

/// Include the resolved weights, placement and GPU, excluding free memory
/// (which changes continuously) and context (the output of the search).
String probeKey(String file, Map<String, String> have, String devices) {
  final cfg = probeSettings(have);
  final paths = <String>{file};
  for (final key in ['ple', 'shard', 'mmproj', 'spec-draft-model']) {
    if (have[key]?.isNotEmpty == true) paths.addAll(have[key]!.split(','));
  }
  final parts = RegExp(
    r'^(.*-)\d{5}(-of-\d{5}\.gguf)$',
  ).firstMatch(p.basename(file));
  if (parts != null) {
    for (final item in File(file).parent.listSync()) {
      final name = p.basename(item.path);
      if (name.startsWith(parts[1]!) && name.endsWith(parts[2]!)) {
        paths.add(item.path);
      }
    }
  }
  final stats = <Object>[];
  for (final path in paths.toList()..sort()) {
    final info = FileStat.statSync(path);
    stats.add([path, info.size, info.modified.millisecondsSinceEpoch]);
  }
  return sha256
      .convert(
        utf8.encode(
          jsonEncode([
            stats,
            devices.replaceAll(RegExp(r'\d+ MiB free'), 'free'),
            probeOptions(have),
            cfg.cacheK,
            cfg.cacheV,
            cfg.flash,
            '${cfg.batch}',
            '${cfg.physical}',
          ]),
        ),
      )
      .toString();
}

typedef ProbeRate = ({int pp, int tg});
typedef ServerProbe =
    Future<ProbeRate?> Function(
      String binary,
      Map<String, String> env,
      List<String> args,
      int context, {
      Future<void>? pressure,
    });

Future<ProbeRate?> probeLlamaServer(
  String binary,
  Map<String, String> env,
  List<String> args,
  int context, {
  Future<void>? pressure,
}) => _privateServer<ProbeRate>(binary, env, args, context, (
  request,
  _,
  _,
) async {
  // Exercise prompt batches and the late cache allocations before accepting
  // a large window. Bound both the token buffer and the inference time.
  final seed = (await request('/tokenize', {
    'content': 'A little robot explored a city by the sea. ',
  }).timeout(const Duration(seconds: 5)))?['tokens'];
  if (seed is! List || seed.isEmpty || !seed.every((e) => e is int)) {
    return null;
  }
  final length = math.min(context - 256, 131072);
  final stress = await request('/completion', {
    'prompt': List.generate(length, (i) => seed[i % seed.length]),
    'n_predict': 8,
    'ignore_eos': true,
    'temperature': 0,
    'cache_prompt': false,
    'stream': false,
  }).timeout(const Duration(minutes: 5));
  if (stress?['truncated'] != false ||
      stress?['tokens_evaluated'] is! int ||
      (stress!['tokens_evaluated'] as int) < length ||
      stress['tokens_predicted'] != 8) {
    return null;
  }
  final result = await request('/completion', {
    'prompt':
        'Write a detailed story about a small robot exploring a city by the sea. Once upon a time',
    'n_predict': 128,
    'temperature': 0,
    'ignore_eos': true,
    'cache_prompt': false,
    'stream': false,
  }).timeout(const Duration(minutes: 2));
  final timings = result?['timings'];
  if (timings is! Map ||
      result?['truncated'] == true ||
      result?['content'] is! String ||
      (result!['content'] as String).trim().isEmpty ||
      timings['predicted_n'] != 128) {
    return null;
  }
  final pp = timings['prompt_per_second'], tg = timings['predicted_per_second'];
  if (pp is! num ||
      tg is! num ||
      !pp.isFinite ||
      !tg.isFinite ||
      pp <= 0 ||
      tg <= 0) {
    return null;
  }
  return (pp: pp.round(), tg: tg.round());
}, pressure: pressure);

/// The caller resolves the executable, model and permitted draft options.
/// No server is retained between drafts or shared with a running provider.
Future<Map<String, dynamic>> probeDraft(
  String binary,
  Map<String, String> env,
  List<String> args,
  int context,
  void Function(double) progress, {
  DraftChallenge? challenge,
}) async {
  const refused = {'refused': 'probe'};
  if (!Platform.isLinux || context <= 256) return refused;
  try {
    final result = await _privateServer<Map<String, dynamic>>(
      binary,
      env,
      args,
      context,
      (request, startupMs, props) async {
        if (props['total_slots'] != 1) return refused;
        return runDraftWorkload(
          request,
          context,
          startupMs,
          progress,
          challenge: challenge,
        );
      },
    );
    return result ?? refused;
  } on Object {
    return refused;
  }
}

/// Private UNIX socket in a new 0700 directory. No port to race or service to
/// reconfigure. The health endpoint can return 503 throughout model loading.
Future<T?> _privateServer<T>(
  String binary,
  Map<String, String> env,
  List<String> args,
  int context,
  Future<T?> Function(ProbeRequest, int, Map) run, {
  Future<void>? pressure,
}) async {
  final dir = await Directory.systemTemp.createTemp('maprisma-tune-');
  final socket = p.join(dir.path, 'probe.sock');
  final client = HttpClient()
    ..findProxy = ((_) => 'DIRECT')
    ..connectionFactory = (_, _, _) => Socket.startConnect(
      InternetAddress(socket, type: InternetAddressType.unix),
      0,
    );
  Process? child;
  var stopping = false;
  final cancel = ProcessSignal.sigterm.watch().listen((_) {
    stopping = true;
    child?.kill(ProcessSignal.sigkill);
    client.close(force: true);
  });
  var exited = false;
  Future<Map?> request(String path, [Map? body]) async {
    final req = await client.openUrl(
      body == null ? 'GET' : 'POST',
      Uri.http('localhost', path),
    );
    req.followRedirects = false;
    if (body != null) {
      final payload = utf8.encode(jsonEncode(body));
      req.headers.contentType = ContentType.json;
      req.contentLength = payload.length;
      req.add(payload);
    }
    final res = await req.close();
    final bytes = <int>[];
    await for (final c in res) {
      if (bytes.length + c.length > 1024 * 1024) {
        throw const FormatException('Oversized server response');
      }
      bytes.addAll(c);
    }
    if (res.statusCode != 200) return null;
    final value = jsonDecode(utf8.decode(bytes));
    return value is Map ? value : null;
  }

  try {
    final wait = Stopwatch()..start();
    child = await Process.start(
      binary,
      [
        ...args,
        '--ctx-size',
        '$context',
        '--parallel',
        '1',
        '--fit',
        'off',
        '--no-webui',
        '--host',
        socket,
      ],
      environment: {
        for (final e in env.entries)
          if (!e.key.startsWith('LLAMA_ARG_')) e.key: e.value,
      },
      includeParentEnvironment: false,
    );
    unawaited(child.stdin.close().catchError((_) {}));
    if (stopping) return null;
    unawaited(child.stdout.drain<void>());
    unawaited(child.stderr.drain<void>());
    unawaited(
      child.exitCode.then<void>((_) {
        exited = true;
      }),
    );
    // A peak below the required free margin already invalidates this
    // attempt. Stop only our child and reap it before starting a retry.
    if (pressure != null) {
      unawaited(
        pressure.then((_) {
          if (!exited) child?.kill(ProcessSignal.sigkill);
        }),
      );
    }
    while (true) {
      if (stopping || exited || wait.elapsed > const Duration(minutes: 3)) {
        return null;
      }
      await Future<void>.delayed(const Duration(milliseconds: 200));
      if (FileSystemEntity.typeSync(socket) == FileSystemEntityType.notFound) {
        continue;
      }
      try {
        if ((await request(
              '/health',
            ).timeout(const Duration(seconds: 3)))?['status'] ==
            'ok') {
          break;
        }
      } on TimeoutException {
        continue;
      } on HttpException {
        continue;
      } on SocketException {
        continue;
      }
    }
    final startupMs = wait.elapsedMilliseconds;
    final props = await request('/props').timeout(const Duration(seconds: 5));
    if (props == null ||
        props['default_generation_settings'] is! Map ||
        props['default_generation_settings']['n_ctx'] != context) {
      return null;
    }
    return await run(request, startupMs, props);
  } on IOException {
    return null;
  } on TimeoutException {
    return null;
  } on FormatException {
    return null;
  } finally {
    client.close(force: true);
    if (child != null && !exited) {
      child.kill(stopping ? ProcessSignal.sigkill : ProcessSignal.sigterm);
      try {
        await child.exitCode.timeout(const Duration(seconds: 5));
      } on TimeoutException {
        child.kill(ProcessSignal.sigkill);
        await child.exitCode;
      }
    }
    await dir.delete(recursive: true);
    await cancel.cancel();
    if (stopping) exit(143);
  }
}
