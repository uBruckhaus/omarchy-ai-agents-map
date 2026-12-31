import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'ollama_workload.dart';
import 'strata_workload.dart';

const _inner = '/opt/maprisma-probe';
const _refused = {'refused': 'probe'};

/// A fresh PID namespace contains the runner children even on forced worker
/// exit. Only the inner core talks to loopback. No host port is ever tried.
Future<Map<String, dynamic>> privateProbe({
  required List<String> mounts,
  required Map<String, dynamic> input,
  required void Function(double) progress,
  String? Function()? guard,
}) async {
  if (!File('/usr/bin/bwrap').existsSync() ||
      !Platform.resolvedExecutable.endsWith('/maprisma-core')) {
    return {'refused': 'unsupported'};
  }
  final args = [
    '--new-session',
    '--die-with-parent',
    '--unshare-user',
    '--unshare-net',
    '--unshare-pid',
    '--unshare-ipc',
    '--clearenv',
    '--proc',
    '/proc',
    '--dev',
    '/dev',
    '--ro-bind',
    '/sys',
    '/sys',
    '--ro-bind',
    '/usr',
    '/usr',
    for (final path in [
      '/lib',
      '/lib64',
      '/bin',
      '/etc/ld.so.cache',
      '/etc/passwd',
      '/etc/group',
      '/etc/hosts',
    ]) ...['--ro-bind-try', path, path],
    for (final path in [
      '/dev/dri',
      '/dev/kfd',
      '/dev/nvidiactl',
      '/dev/nvidia-uvm',
      for (var i = 0; i < 8; i++) '/dev/nvidia$i',
    ]) ...['--dev-bind-try', path, path],
    '--tmpfs',
    '/tmp',
    '--dir',
    '/home/test',
    ...mounts,
    '--ro-bind',
    Platform.resolvedExecutable,
    _inner,
    '--chdir',
    '/home/test',
    '--setenv',
    'HOME',
    '/home/test',
    '--setenv',
    'PATH',
    '/usr/bin',
    '--setenv',
    'LANG',
    'C.UTF-8',
    '--',
    _inner,
    '--private-probe',
  ];
  final sandbox = await Process.start(
    '/usr/bin/bwrap',
    args,
    workingDirectory: '/',
    includeParentEnvironment: false,
  );
  return collectProbe(sandbox, input, progress, guard);
}

/// Keep the guard's decision even if terminating the child cuts a JSON line
/// or breaks the input pipe. A protocol error alone is a failed probe.
Future<Map<String, dynamic>> collectProbe(
  Process sandbox,
  Map<String, dynamic> input,
  void Function(double) progress,
  String? Function()? guard,
) async {
  sandbox.stderr.drain<void>();
  String? stopped;
  final watch = guard == null
      ? null
      : Timer.periodic(const Duration(milliseconds: 250), (timer) {
          try {
            stopped = guard();
          } on Object {
            stopped = 'sensors';
          }
          if (stopped != null) {
            timer.cancel();
            sandbox.kill(ProcessSignal.sigkill);
          }
        });
  try {
    sandbox.stdin.writeln(jsonEncode(input));
    await sandbox.stdin.close();
    Map<String, dynamic>? result;
    await sandbox.stdout
        .transform(utf8.decoder)
        .transform(const LineSplitter())
        .forEach((line) {
          final data = jsonDecode(line);
          if (data is num && data >= 0 && data <= 1) {
            progress(data.toDouble());
          } else if (data is Map<String, dynamic> && result == null) {
            result = data;
          } else {
            throw const FormatException('Invalid test reply');
          }
        })
        .timeout(const Duration(minutes: 10));
    final status = await sandbox.exitCode.timeout(const Duration(seconds: 5));
    if (stopped != null) return {'refused': stopped};
    return status == 0 ? result ?? _refused : _refused;
  } on TimeoutException {
    return {'refused': stopped ?? 'probe'};
  } on FormatException {
    return {'refused': stopped ?? 'probe'};
  } on IOException {
    return {'refused': stopped ?? 'probe'};
  } finally {
    watch?.cancel();
    sandbox.kill(ProcessSignal.sigkill);
    await sandbox.exitCode;
  }
}

/// Private entry point of the bundled AOT core inside Bubblewrap.
Future<int> privateProbeMain() async {
  if (!Platform.isLinux || Platform.resolvedExecutable != _inner || pid != 2) {
    return 2;
  }
  final client = HttpClient()
    ..connectionTimeout = const Duration(seconds: 2)
    ..findProxy = (_) => 'DIRECT';
  Future<Map?> request(String route, Map? body) async {
    final req = await client.openUrl(
      body == null ? 'GET' : 'POST',
      Uri.http('127.0.0.1:11434', route),
    );
    req.followRedirects = false;
    if (body != null) {
      req.headers.contentType = ContentType.json;
      req.add(utf8.encode(jsonEncode(body)));
    }
    final response = await req.close();
    final bytes = <int>[];
    await for (final chunk in response) {
      // A non-streaming generation can include the entire prompt as an
      // array of token IDs. Keep this reply bounded and discard that array.
      final limit =
          const {'/api/generate', '/metrics', '/tokenize'}.contains(route)
          ? 1024 * 1024
          : 65536;
      if (bytes.length + chunk.length > limit) throw const FormatException();
      bytes.addAll(chunk);
    }
    if (response.statusCode != 200) return null;
    final result = jsonDecode(utf8.decode(bytes));
    if (result is! Map) return null;
    result.remove('context');
    return result;
  }

  Process? server;
  try {
    final data = jsonDecode(await stdin.transform(utf8.decoder).join()) as Map;
    final strata = data['strata'] as Map?;
    final settings = Map<String, String>.from(data['options'] as Map? ?? {});
    if (strata != null) {
      final file = File(
        '/home/test/.local/share/strata/install/strata-test.json',
      );
      file.createSync(recursive: true);
      file.writeAsStringSync(jsonEncode(strata));
    }
    final timer = Stopwatch()..start();
    server = strata != null
        ? await Process.start(
            '/home/test/.local/share/strata/terminal/current/bin/strata',
            [
              'serve',
              '--profile',
              '/home/test/.local/share/strata/install/strata-test.json',
              '--host',
              '127.0.0.1',
              '--port',
              '11434',
              '--parallel',
              '1',
              '--offline',
              '--shutdown-timeout',
              '1',
              '--output',
              'jsonl',
            ],
            environment: {'OMP_NUM_THREADS': '3', 'USER': 'test'},
          )
        : await Process.start(
            '/opt/ollama/bin/ollama',
            ['serve'],
            environment: {
              ...settings,
              'OLLAMA_HOST': '127.0.0.1:11434',
              'OLLAMA_MODELS': '/models',
              'OLLAMA_NO_CLOUD': '1',
              'OLLAMA_NOPRUNE': '1',
              'OLLAMA_VULKAN': '1',
            },
          );
    server.stdout.drain<void>();
    server.stderr.drain<void>();
    var stopped = false;
    unawaited(
      server.exitCode.then((_) {
        stopped = true;
      }),
    );
    while (true) {
      if (stopped || timer.elapsed.inSeconds >= (strata != null ? 180 : 20)) {
        return 1;
      }
      try {
        if (strata != null) {
          if ((await request(
                '/health',
                null,
              ).timeout(const Duration(seconds: 10)))?['loaded'] ==
              true) {
            break;
          }
        } else if ((await request('/api/version', null))?['version']
            is String) {
          break;
        }
      } on SocketException {
        // Wait for this isolated server to bind.
      }
      await Future<void>.delayed(const Duration(milliseconds: 100));
    }
    final startup = timer.elapsedMilliseconds;
    final result = strata != null
        ? await runStrataWorkload(
            request: request,
            model: strata['model_name'] as String,
            context: data['context'] as int,
            resident: data['resident'] as int,
            kv: data['kv'] as String,
            codes: List<String>.from(data['codes'] as List),
            progress: stdout.writeln,
          )
        : await runOllamaWorkload(
            request: request,
            model: data['model'] as String,
            context: int.parse(settings['OLLAMA_CONTEXT_LENGTH']!),
            smallerContext: data['smaller'] as int,
            codes: List<String>.from(data['codes'] as List),
            digest: data['digest'] as String,
            progress: stdout.writeln,
          );
    if (result['startup_ms'] is int) {
      result['startup_ms'] = (result['startup_ms'] as int) + startup;
      result.remove('gpu_bytes');
    }
    stdout.writeln(jsonEncode(result));
    await stdout.flush();
    return 0;
  } on Object {
    return 1;
  } finally {
    client.close(force: true);
    server?.kill(ProcessSignal.sigkill);
  }
}
