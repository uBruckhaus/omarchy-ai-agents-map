import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:path/path.dart' as p;
import 'adapter_assets.g.dart';
import 'installers.dart' show InstallHost, KoboldCppInstaller;
import 'strata.dart';
import 'model_downloads.dart';
import 'model_capacity.dart';
import 'model_hub.dart';
import 'provider_scans.dart';
import 'scan_files.dart';
import 'local_server.dart' show checkOwnPeer, loopbackListeners, ownPort;
export 'local_server.dart' show loopbackListeners, ownPort;

/// llm_engine.MODEL_KEY (Python's \w is Unicode).
final modelKey = RegExp(
  r'^[A-Za-z0-9][\p{L}\p{N}_.:/@+-]{0,199}$',
  unicode: true,
);

int portOf(RuntimeRecord rt) {
  final at = rt.address.lastIndexOf(':');
  return at < 0 ? 0 : portNumber(rt.address.substring(at + 1));
}

/// One deadline for a whole local HTTP exchange (connect, headers and body):
/// at `total` the client is closed by force, which ends a read in progress —
/// also a reply that trickles in below any per-chunk timeout. null then.
Future<T?> withHttpDeadline<T>(
  HttpClient client,
  Duration total,
  Future<T> Function() exchange,
) async {
  final timer = Timer(total, () => client.close(force: true));
  try {
    return await exchange().timeout(
      total + const Duration(milliseconds: 200),
      onTimeout: () {
        client.close(force: true);
        throw TimeoutException('the local server took too long');
      },
    );
  } on Object {
    return null;
  } finally {
    timer.cancel();
  }
}

/// Direct loopback only. Callers must also check the listener before opening
/// a request and disable redirects on the request.
HttpClient localProviderClient(int port, Duration timeout) {
  final client = HttpClient()
    ..connectionTimeout = timeout
    ..findProxy = (_) => 'DIRECT';
  if (Platform.isWindows) {
    client.connectionFactory = (_, _, _) async {
      final task = await Socket.startConnect(
        InternetAddress.loopbackIPv4,
        port,
      );
      return ConnectionTask.fromSocket(
        task.socket.then((socket) async {
          try {
            await checkOwnPeer(socket, port, uid: null);
            return socket;
          } catch (_) {
            socket.destroy();
            rethrow;
          }
        }),
        task.cancel,
      );
    };
  }
  return client;
}

/// gpu_usage.http_json: a JSON reply from our own server on 127.0.0.1, or null.
/// `timeout` is the budget for the whole exchange (withHttpDeadline).
Future<dynamic> httpJson(
  int port,
  String path,
  int uid, {
  String method = 'GET',
  Map? body,
  Duration timeout = const Duration(milliseconds: 1500),
}) async {
  if (port < 1 ||
      port > 65535 ||
      !path.startsWith('/') ||
      !ownPort(port, uid)) {
    return null;
  }
  final client = localProviderClient(port, timeout);
  try {
    return await withHttpDeadline<dynamic>(client, timeout, () async {
      final request = await client.openUrl(
        method,
        Uri.parse('http://127.0.0.1:$port$path'),
      );
      request.followRedirects = false;
      if (body != null) {
        // One body with its length, as http.client sends it (no chunked encoding).
        final data = utf8.encode(jsonEncode(body));
        request.headers.contentType = ContentType.json;
        request.contentLength = data.length;
        request.add(data);
      }
      final response = await request.close();
      final bytes = <int>[];
      await for (final chunk in response) {
        bytes.addAll(chunk);
        if (bytes.length > 1024 * 1024) return null;
      }
      if (response.statusCode >= 300) return null;
      return bytes.isEmpty ? null : jsonDecode(utf8.decode(bytes));
    });
  } finally {
    client.close(force: true);
  }
}

/// llm_engine._run: no shell, bounded output, 30 s.
Future<(bool, String)> runCommand(
  List<String> argv, {
  Duration timeout = const Duration(seconds: 30),
}) async {
  try {
    final process = await Process.start(argv.first, argv.skip(1).toList());
    unawaited(process.stdin.close());
    final out = <int>[];
    final done = Future.wait([
      process.stdout.forEach(
        (c) => out.length < 64 * 1024 ? out.addAll(c) : null,
      ),
      process.stderr.forEach(
        (c) => out.length < 64 * 1024 ? out.addAll(c) : null,
      ),
    ]);
    final code = await process.exitCode.timeout(
      timeout,
      onTimeout: () {
        process.kill(ProcessSignal.sigkill);
        return -1;
      },
    );
    await done.timeout(const Duration(seconds: 1), onTimeout: () => []);
    final lines = utf8.decode(out, allowMalformed: true).trim().split('\n');
    final last = lines.isEmpty ? '' : lines.last;
    return (code == 0, last.length > 300 ? last.substring(0, 300) : last);
  } on ProcessException {
    return (false, 'not found');
  }
}

/// flutter_providers.validate and execute for the runtime and model actions.
final class ProviderOps {
  ProviderOps(
    this.files,
    this.providers, {
    Future<(bool, String)> Function(List<String> argv)? runner,
  }) : _runner = runner ?? runCommand;
  final ScanFiles files;
  final ProviderScans providers;
  final Future<(bool, String)> Function(List<String> argv) _runner;
  static const shapes = {
    'runtime.start': {'key'},
    'runtime.stop': {'key'},
    'model.load': {'key', 'model'},
    'model.unload': {'key', 'model'},
    'model.import': {'key', 'path'},
    'models.search': {'query'},
    'models.files': {'repo'},
    'models.download': {'key', 'repo', 'file', 'size'},
    'models.pull': {'key', 'name'},
  };

  static const optionalShapes = {
    'models.download': {'into'},
  };

  /// flutter_providers.validate.
  static void validate(String operation, Map params) {
    final shape = shapes[operation];
    if (shape == null) {
      throw const FormatException('Unknown provider operation');
    }
    final optional = optionalShapes[operation] ?? const <String>{};
    final allowed = {...shape, ...optional};
    if (!shape.every(params.containsKey) ||
        !params.keys.every(allowed.contains) ||
        params.entries.any(
          (e) =>
              e.key != 'size' && (e.value is! String || e.value.length > 4096),
        )) {
      throw const FormatException('Invalid provider operation');
    }
    if (params.containsKey('into')) {
      final into = (params['into'] as String).trim();
      if (into.isEmpty ||
          into.contains('\x00') ||
          into.contains('\n') ||
          into.contains('\r') ||
          !(into.startsWith('/') || into.startsWith('~/')) ||
          p.split(into).contains('..')) {
        throw const FormatException('Invalid model folder');
      }
    }
    if (operation == 'models.download' &&
        (params['size'] is! int || (params['size'] as int) < 0)) {
      throw const FormatException('Invalid model size');
    }
    if (params.containsKey('repo') &&
        !ModelHub.repoRe.hasMatch(params['repo'] as String)) {
      throw const FormatException('Invalid model repository');
    }
    if (params.containsKey('model') &&
        !modelKey.hasMatch(params['model'] as String)) {
      throw const FormatException('Invalid model name');
    }
    if (operation == 'models.search') {
      final length = (params['query'] as String).trim().length;
      if (length < 1 || length > 120) {
        throw const FormatException('Invalid search');
      }
    }
    if (operation == 'models.pull' &&
        !ModelHub.ollamaNameRe.hasMatch(params['name'] as String)) {
      throw const FormatException('Invalid pull name');
    }
    // The entry's shown name, as models_ctl.files gives it (no folder, no
    // .gguf); its paths are looked up again from the model host.
    if (operation == 'models.download') {
      final file = params['file'] as String;
      if (!RegExp(r'^[A-Za-z0-9._-]{1,255}$').hasMatch(file) ||
          file == '.' ||
          file == '..') {
        throw const FormatException('Invalid model filename');
      }
    }
  }

  Map get _engines => providerFacts['engines'] as Map;
  int get uid => files.posix.uid;

  String? lmsBinary() {
    for (final folder in (files.identity.environment['PATH'] ?? '').split(
      ':',
    )) {
      if (folder.isNotEmpty && FileSystemEntity.isFileSync('$folder/lms')) {
        return '$folder/lms';
      }
    }
    final own = files.expand('~/.lmstudio/bin/lms');
    return FileSystemEntity.isFileSync(own) ? own : null;
  }

  bool canControl(RuntimeRecord rt) => rt.key == 'strata'
      ? rt.installed &&
            StrataFacts(files).binary() != null &&
            StrataFacts(files).lastPreset().$1.isNotEmpty
      : (_engines[rt.key] as Map?)?['lms_control'] == true
      ? rt.installed && (rt.service.isNotEmpty || lmsBinary() != null)
      : rt.installed && rt.service.isNotEmpty;

  /// provider_strata.Engine.start / stop: its CLI with the launch preset used
  /// last (it returns once the model serves), and `strata launch --stop`.
  Future<(bool, String)> _strata(bool start) async {
    final strata = StrataFacts(files), binary = strata.binary();
    if (binary == null) return (false, 'strata not found');
    if (!start) return runCommand([binary, 'launch', '--stop']);
    final preset = strata.lastPreset().$1;
    if (preset.isEmpty) {
      return (
        false,
        'no saved launch preset; start one model with `~/.local/bin/strata launch` first',
      );
    }
    return runCommand([
      binary,
      'launch',
      '--preset',
      preset,
      '--yes',
      '--no-tui',
    ], timeout: StrataFacts.startTimeout);
  }

  Future<(bool, String)> _systemctl(String verb, RuntimeRecord rt) =>
      _runner(['systemctl', '--user', verb, '${rt.service}.service']);

  Future<(bool, String)> _lmsRun(List<String> args) async {
    final binary = lmsBinary();
    return binary == null
        ? (false, 'lms not found')
        : runCommand([binary, ...args]);
  }

  Future<(bool, String)> start(RuntimeRecord rt) async {
    if (rt.key == 'strata') return _strata(true);
    if (rt.key == 'lmstudio' && rt.service.isEmpty) {
      return _lmsRun(['server', 'start']);
    }
    return rt.service.isNotEmpty
        ? _systemctl('start', rt)
        : (false, 'no way to start it');
  }

  Future<(bool, String)> stop(RuntimeRecord rt) async {
    if (rt.key == 'strata') return _strata(false);
    if (rt.key == 'lmstudio' && rt.service.isEmpty) {
      return _lmsRun(['server', 'stop']);
    }
    return rt.service.isNotEmpty
        ? _systemctl('stop', rt)
        : (false, 'no way to stop it');
  }

  bool _router(String key) => key == 'llamacpp' || key == 'jan';

  Future<(bool, String)> _engineLoad(RuntimeRecord rt, String model) async {
    final port = portOf(rt);
    if (_router(rt.key)) {
      final reply = await httpJson(
        port,
        '/models/load',
        uid,
        method: 'POST',
        body: {'model': model},
        timeout: const Duration(seconds: 300),
      );
      return reply != null ? (true, '') : (false, 'it did not load the model');
    }
    if (rt.key == 'ollama') {
      final reply = await httpJson(
        port,
        '/api/generate',
        uid,
        method: 'POST',
        body: {'model': model, 'keep_alive': '30m'},
        timeout: const Duration(seconds: 300),
      );
      return reply != null ? (true, '') : (false, 'it did not load the model');
    }
    if (rt.key == 'lmstudio') return _lmsRun(['load', '--', model]);
    return (false, 'it cannot be asked to load a model');
  }

  Future<(bool, String)> unloadModel(RuntimeRecord rt, String model) async {
    if (!modelKey.hasMatch(model)) return (false, 'not a model name');
    final port = portOf(rt);
    if (_router(rt.key)) {
      final reply = await httpJson(
        port,
        '/models/unload',
        uid,
        method: 'POST',
        body: {'model': model},
        timeout: const Duration(seconds: 30),
      );
      return reply != null
          ? (true, '')
          : (false, 'it did not unload the model');
    }
    if (rt.key == 'ollama') {
      final reply = await httpJson(
        port,
        '/api/generate',
        uid,
        method: 'POST',
        body: {'model': model, 'keep_alive': 0},
        timeout: const Duration(seconds: 30),
      );
      return reply != null
          ? (true, '')
          : (false, 'it did not unload the model');
    }
    if (rt.key == 'lmstudio') return _lmsRun(['unload', '--', model]);
    if (rt.key == 'koboldcpp') {
      final reply = await httpJson(
        port,
        '/api/admin/reload_config',
        uid,
        method: 'POST',
        body: {'filename': 'unload_model'},
        timeout: const Duration(seconds: 30),
      );
      return reply is Map && reply['success'] == true
          ? (true, '')
          : (false, 'KoboldCpp did not unload');
    }
    // Engines that cannot unload one model stop the server (unload_all).
    return canControl(rt) ? stop(rt) : (false, 'no way to stop it');
  }

  /// runtime_ctl.load: the local LLM started first when nothing listens yet.
  Future<(bool, String)> load(RuntimeRecord rt, String model) async {
    if (!modelKey.hasMatch(model)) return (false, 'not a model name');
    if ((_engines[rt.key] as Map?)?['can_load'] != true) {
      return (false, 'it cannot be asked to load a model');
    }
    final port = portOf(rt);
    if (port == 0) return (false, 'no address');
    if (loopbackListeners(port).isEmpty) {
      final (ok, why) = await start(rt);
      if (!ok) return (false, why);
      final until = DateTime.now().add(const Duration(seconds: 30));
      while (loopbackListeners(port).isEmpty) {
        if (DateTime.now().isAfter(until)) return (false, 'it did not start');
        await Future<void>.delayed(const Duration(milliseconds: 500));
      }
    }
    return _engineLoad(rt, model);
  }

  RuntimeRecord runtime(String key) {
    final found = providers.scan().where((r) => r.key == key).toList();
    if (found.isEmpty) throw const FormatException('Unknown local provider');
    return found.first;
  }

  Future<Map<String, dynamic>> execute(
    String operation,
    Map params, {
    ModelHub? hub,
    Progress? progress,
    String Function(String)? translate,
  }) async {
    progress ??= (_, _) {};
    translate ??= (text) => text;
    validate(operation, params);
    hub ??= ModelHub();
    if (operation == 'models.search') {
      return {
        'repos': await hub.search(
          (params['query'] as String).trim(),
          limit: 25,
        ),
      };
    }
    if (operation == 'models.files') {
      final repo = params['repo'] as String;
      final hardware = await modelCapacity(files, providers);
      final entries = await hub.files(repo, vram: hardware['vram_total'] ?? 0);
      final visible = entries.take(100).toList();
      for (final entry in visible) {
        final issue = ModelFiles.downloadProblem(entry, entries);
        final pull = ModelFiles.ollamaPullProblem(entry, entries);
        if (issue.isNotEmpty) entry['download_issue'] = issue;
        if (pull.isNotEmpty) entry['pull_issue'] = pull;
      }
      ModelHub.recommend(visible, (e) => e['download_issue'] == null);
      return {'repo': repo, 'files': visible, 'hardware': hardware};
    }
    final rt = runtime(params['key'] as String);
    if (!rt.installed) throw const FormatException('Provider is not installed');
    if (operation.startsWith('runtime.')) {
      if (!canControl(rt)) {
        throw const FormatException('Provider cannot be controlled');
      }
      final (ok, _) = operation == 'runtime.start'
          ? await start(rt)
          : await stop(rt);
      if (!ok) throw StateError('Provider operation failed');
    } else if (operation == 'model.load' || operation == 'model.unload') {
      final model = params['model'] as String;
      if (!rt.models.contains(model) ||
          (_engines[rt.key] as Map?)?['can_load'] != true) {
        throw const FormatException('Model unavailable');
      }
      final (ok, _) = operation == 'model.load'
          ? await load(rt, model)
          : await unloadModel(rt, model);
      if (!ok) throw StateError('Model operation failed');
    } else {
      await _addModel(operation, params, rt, hub, progress, translate);
    }
    return {'ok': true};
  }

  /// flutter_providers.execute for model.import, models.pull and
  /// models.download.
  Future<void> _addModel(
    String operation,
    Map params,
    RuntimeRecord rt,
    ModelHub hub,
    Progress progress,
    String Function(String) translate,
  ) async {
    // KoboldCpp's engine.refresh: a .kcpps per new model file, when the app
    // installed it (install_ctl.KoboldCpp.sync).
    Future<void> refresh() async {
      if (rt.key != 'koboldcpp') return;
      final kobold = KoboldCppInstaller(
        InstallHost(files.identity.home, files.posix),
      );
      final folder = kobold.modelsFolder();
      if (kobold.installedFolder() != null && folder.isNotEmpty) {
        await kobold.sync(folder);
      }
    }

    final download = '${(_engines[rt.key] as Map?)?['download'] ?? ''}';
    final models = ModelFiles(files.posix, hub: hub);
    Future<void> pull(String name) async {
      final port = portOf(rt);
      if (loopbackListeners(port).isEmpty) {
        progress(0.0, translate('Starting Ollama…'));
        await start(rt);
        for (var attempt = 0; attempt < 40; attempt++) {
          if (loopbackListeners(port).isNotEmpty) break;
          await Future<void>.delayed(const Duration(milliseconds: 500));
        }
      }
      await models.ollamaPull(name, rt.address, progress);
    }

    if (operation == 'model.import') {
      final given = files.expand(params['path'] as String);
      if (!p.isAbsolute(given)) {
        throw const FormatException('Expected an absolute model path');
      }
      final path = File(given).resolveSymbolicLinksSync();
      if (!FileSystemEntity.isFileSync(path) ||
          p.extension(path).toLowerCase() != '.gguf' ||
          !const {'file', 'pull'}.contains(download)) {
        throw const FormatException('Expected a GGUF model file');
      }
      if (rt.key == 'ollama') {
        await models.ollamaCreate(path, rt.address);
      } else {
        if (rt.modelsDir.isEmpty) {
          throw FormatException('${rt.name} has no model folder yet');
        }
        models.addLocal(rt.key, files.expand(rt.modelsDir), path);
      }
      await refresh();
    } else if (operation == 'models.pull') {
      if (download != 'pull') {
        throw const FormatException('Provider does not support pulls');
      }
      await pull(params['name'] as String);
    } else {
      // The file's metadata again from the fixed model host: no client URLs,
      // destination paths, sizes or split-part paths enter the downloader.
      final entries = await hub.files(params['repo'] as String);
      final entry = entries
          .where((e) => e['name'] == params['file'])
          .firstOrNull;
      if (entry == null) throw const FormatException('Model file unavailable');
      if (ModelFiles.downloadProblem(entry, entries).isNotEmpty) {
        throw const FormatException('Model file is ambiguous or incomplete');
      }
      if (entry['size'] != params['size']) {
        throw const FormatException(
          'Model metadata changed; select the file again',
        );
      }
      if (download == 'pull') {
        if (ModelFiles.ollamaPullProblem(entry, entries).isNotEmpty) {
          throw const FormatException(
            'This model cannot be pulled by this provider',
          );
        }
        if (hub.base != ModelHub.hf) {
          throw const FormatException(
            'Ollama downloads Hugging Face models only from huggingface.co.',
          );
        }
        await pull(ModelFiles.ollamaNameFor(params['repo'] as String, entry));
      } else if (download == 'file') {
        final rawInto = params['into'];
        final into = rawInto is String && rawInto.trim().isNotEmpty
            ? files.expand(rawInto.trim())
            : null;
        if (rt.modelsDir.isEmpty && into == null) {
          throw const FormatException('Provider has no model destination');
        }
        await models.downloadGguf(
          rt.key,
          rt.modelsDir.isNotEmpty ? files.expand(rt.modelsDir) : '',
          params['repo'] as String,
          entry,
          progress,
          into: into,
        );
        await refresh();
      } else {
        throw const FormatException('Provider has no model destination');
      }
    }
  }
}
