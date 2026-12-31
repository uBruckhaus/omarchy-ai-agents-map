import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'benchmark_sandbox.dart';
import 'comparison_evidence.dart';
import 'document_benchmark.dart';
import 'local_server.dart' show checkOwnPeer;
import 'model_guard.dart';
import 'provider_ops.dart';
import 'provider_scans.dart';
import 'read_service.dart';
import 'setup_diagnostics.dart';

part 'acp_session.dart';
part 'benchmark_session.dart';

const _question = 'What is 7 plus 5? Reply only with the number.';
const _file =
    'Read /project/proof.txt once using your file reading tool. Reply with the six digits inside the file only. Omit line numbers.';
const _chat = '/v1/chat/completions';
const _timeout = Duration(seconds: 45);

bool validBenchmarkRequest(Map params) =>
    params.length == 4 &&
    benchmarkAgents.contains(params['agent']) &&
    (params['goal'] != 'session' ||
        benchmarkSessionAgents.contains(params['agent'])) &&
    benchmarkProviders.contains(params['key']) &&
    validBenchmarkModel(params['model']) &&
    const {
      'session',
      'balanced',
      'fast',
      'coding',
      'long_context',
      'several_agents',
      'quiet',
    }.contains(params['goal']);

Future<Map<String, dynamic>> benchmarkAgent(
  ReadService reads,
  Map params,
  String relay,
  void Function(double) progress, {
  bool comparison = false,
}) async {
  if (!Platform.isLinux ||
      !validBenchmarkRequest(params) ||
      comparison && params['goal'] == 'session' ||
      !RegExp(r'^/tmp/maprisma-check-[A-Za-z0-9]+$').hasMatch(relay)) {
    throw const FormatException('Invalid benchmark');
  }
  const unavailable = {'refused': 'unavailable'};
  final agent = params['agent'] as String;
  final model = params['model'] as String;
  final goal = params['goal'] as String;
  final key = params['key'] as String;
  try {
    final setup = await diagnoseSetup(reads, {'agent': agent, 'key': key});
    final paths = (setup['paths'] as List).whereType<Map>().where(
      (p) =>
          p['benchmark'] == true && p['agent'] == agent && p['model'] == model,
    );
    if (paths.length != 1) return unavailable;
    final path = paths.single;
    final app = reads.catalog
        .scan()
        .where((a) => a.command == agent && a.installed)
        .single;
    final program = reads.catalog.resolveProgram(app.adapter);
    if (program == null) return unavailable;
    final scans = ProviderScans(reads.files);
    final rt = scans.scan().where((r) => r.key == key).single;
    if (!benchmarkPath(path, rt) || !rt.models.contains(model)) {
      return unavailable;
    }
    final gpu = GpuUsage(reads.files, scans);
    final port = portOf(rt);
    final uid = gpu.uid;
    Future<bool> ready() async {
      if (!ownPort(port, uid)) return false;
      if (key == 'ollama') {
        final ps = await httpJson(port, '/api/ps', uid);
        if (ps is! Map || ps['models'] is! List) return false;
        return (ps['models'] as List).whereType<Map>().any(
          (m) =>
              m['name'] == model &&
              m['remote_host'] == null &&
              m['remote_model'] == null &&
              m['size'] is int &&
              m['size'] > 0,
        );
      }
      final rows = await httpJson(port, '/models', uid);
      if (rows is! Map || rows['data'] is! List) return false;
      return (rows['data'] as List).whereType<Map>().any(
            (m) =>
                m['id'] == model &&
                m['status'] is Map &&
                m['status']['value'] == 'loaded',
          ) ||
          await standaloneModel(rt, uid) == model;
    }

    if ((await gpu.busy() ?? 0) >= GpuUsage.busyPercent) {
      return {'refused': 'busy'};
    }
    if (!await ready()) return unavailable;
    final documents = goal == 'long_context' && !comparison;
    final session = goal == 'session';
    final verify = documents || session;
    final identity = {'key': key, 'agent': agent, 'model': model};
    final initial = verify ? await comparisonEvidence(reads, identity) : null;
    if (verify && initial?['stamp'] == null) return unavailable;
    var changed = false;
    Future<bool> current() async {
      if (changed) return false;
      final valid =
          await ready() &&
          (!verify ||
              (await comparisonEvidence(reads, identity))['stamp'] ==
                  initial?['stamp']);
      if (verify && !valid) changed = true;
      return valid;
    }

    progress(.08);
    if (session) {
      final result = await runBenchmarkSession(
        agent: agent,
        program: program,
        home: reads.files.identity.home,
        socket: '$relay/session',
        model: model,
        context: benchmarkContext(path)!,
        port: port,
        uid: uid,
        ollama: key == 'ollama',
        ready: current,
        progress: progress,
      );
      if (!await current()) return unavailable;
      return result;
    }
    Future<Map<String, dynamic>> ask([DocumentTask? sample]) async {
      final direct = BenchmarkRun(
        port,
        uid,
        model,
        ollama: key == 'ollama',
        document: sample,
        ready: documents ? current : null,
      );
      return direct.runDirect();
    }

    final baseline = await ask();
    Future<Map<String, dynamic>> test(
      String marker, [
      DocumentTask? sample,
    ]) async {
      final run = BenchmarkRun(
        port,
        uid,
        model,
        marker: marker,
        ready: current,
        document: sample,
        ollama: key == 'ollama',
      );
      final socket = sample != null
          ? '$relay/doc-${sample.prompt.length}'
          : '$relay/${marker.isEmpty ? "math" : "file"}';
      final server = await HttpServer.bind(
        InternetAddress(socket, type: InternetAddressType.unix),
        0,
      );
      server.listen(
        run.handle,
        onError: (Object _) {
          run.failed = true;
        },
      );
      Process? child;
      try {
        child = await launchBenchmarkAgent(
          agent: agent,
          program: program,
          home: reads.files.identity.home,
          socket: socket,
          model: model,
          context: benchmarkContext(path)!,
          prompt: sample?.prompt ?? (marker.isEmpty ? _question : _file),
          marker: marker,
        );
        final output = <int>[];
        final exited = child.exitCode;
        await Future.wait<void>([
          child.stdout.forEach((bytes) {
            if (output.length + bytes.length <= 512 * 1024) {
              output.addAll(bytes);
            } else {
              run.failed = true;
            }
          }),
          child.stderr.drain<void>(),
          exited.then((code) {
            if (code != 0) run.failed = true;
          }),
        ]).timeout(const Duration(seconds: 90));
        return run.score(
          agentAnswer(agent, utf8.decode(output, allowMalformed: true)),
        );
      } on Object {
        run.failed = true;
        return run.score('');
      } finally {
        run.close();
        child?.kill(ProcessSignal.sigkill);
        await server.close(force: true);
      }
    }

    progress(.25);
    if (!await ready()) return unavailable;
    final math = await test('');
    progress(documents ? .32 : .60);
    if (!await ready()) return unavailable;
    final file = await test(
      (100000 + Random.secure().nextInt(900000)).toString(),
    );
    Map<String, dynamic>? checks;
    if (documents) {
      progress(.4);
      checks = await runDocuments(
        context: initial?['context'] as int? ?? 0,
        measure: (sample, agent) async {
          if (!await ready()) throw const FormatException();
          return agent ? test('', sample) : ask(sample);
        },
        progress: (v) => progress(.4 + .59 * v),
      );
      if (!await current()) return unavailable;
    }
    progress(1);
    return {
      ...?checks,
      'agent': agent,
      'model': model,
      'goal': goal,
      'direct': baseline,
      'agent_run': math,
      'file_run': file,
      'advice': benchmarkAdvice(
        goal,
        path,
        baseline,
        math,
        file,
        documentAdvice: checks?['advice'] as String?,
      ),
    };
  } on FormatException {
    return unavailable;
  } on Object {
    return {'refused': 'failed'};
  }
}

String agentAnswer(String agent, String text) {
  if (agent == 'hermes') return text.split('\n\nsession_id:').first.trim();
  if (agent == 'openclaw') {
    final start = text.indexOf(RegExp(r'\{\s*"ok"\s*:'));
    if (start < 0) return '';
    final data = jsonDecode(text.substring(start));
    return data is Map && data['ok'] == true && data['final'] is String
        ? data['final']
        : '';
  }
  return text.trim();
}

/// One short cold CLI invocation includes startup and prompt processing.
/// Avoid extrapolating a capacity or speed improvement from a two-digit reply.
String benchmarkAdvice(
  String goal,
  Map path,
  Map direct,
  Map math,
  Map file, {
  String? documentAdvice,
}) {
  if (documentAdvice == 'incomplete') return 'incomplete';
  if ([direct, math, file].any((r) => r['error'] == true)) return 'incomplete';
  if (direct['correct'] != true || math['correct'] != true) return 'accuracy';
  if (file['tool'] != true) return 'tools';
  if (file['correct'] != true) return 'accuracy';
  if (documentAdvice != null) return documentAdvice;
  if (goal == 'quiet') return 'cool';
  if (goal == 'long_context' && path['limiting'] != null) return 'context';
  if (goal == 'several_agents' && path['parallel'] == 1) return 'parallel';
  if (goal == 'coding') return 'keep';
  if (math['ms'] > direct['ms'] * 2 && math['ms'] - direct['ms'] > 1000) {
    return 'agent';
  }
  if (goal == 'fast' && direct['ms'] > 1000) return 'provider';
  return 'keep';
}

/// A one-trial relay. Only the local model receives text, never headers,
/// arbitrary model options, URL content parts or uploaded attachments.
final class BenchmarkRun {
  BenchmarkRun(
    this.port,
    this.uid,
    this.model, {
    this.marker = '',
    this.document,
    this.sessionMessages,
    this.openClawSession = false,
    this.ompSession = false,
    this.ready,
    this.ollama = false,
  });
  final DocumentTask? document;
  final List<String>? sessionMessages;
  final bool openClawSession;
  final bool ompSession;
  int? _input, _startup;
  final bool ollama;
  final Future<bool> Function()? ready;
  final int port, uid;
  final String model, marker;
  final _watch = Stopwatch()..start();
  bool failed = false, _active = false, _closed = false;
  bool _requestedRead = false, _proof = false;
  int _calls = 0;
  int? _first;
  double? _rate;
  String answer = '';
  HttpClient? _client;

  void close() {
    _closed = true;
    _client?.close(force: true);
  }

  Future<Map<String, dynamic>> runDirect() async {
    try {
      await complete({
        'model': model,
        'stream': true,
        'messages': [
          {'role': 'user', 'content': document?.prompt ?? _question},
        ],
      });
    } on Object {
      // Keep completed pairs if the next document exceeds a provider limit.
      // The caller independently rejects stale bindings after the trial.
      if (document == null) rethrow;
      failed = true;
    } finally {
      close();
    }
    return score(answer);
  }

  bool matchesDocument(String value) =>
      value.trim().split(RegExp(r'\s+')).join(' ') == document?.expected;

  Map<String, dynamic> score(String text) {
    final error = failed || _active || _calls == 0 || text.trim().isEmpty;
    return {
      'ms': _watch.elapsedMilliseconds,
      'correct':
          !error &&
          (document != null
              ? matchesDocument(text) && matchesDocument(answer)
              : text.trim() == (marker.isEmpty ? '12' : marker)),
      if (document != null) 'input': ?_input,
      if (document != null) 'startup_ms': ?_startup,
      if (error) 'error': true,
      'first_ms': ?_first,
      'tg': ?_rate,
      if (marker.isNotEmpty) 'tool': _proof,
    };
  }

  Future<void> handle(HttpRequest request) async {
    final res = request.response..persistentConnection = false;
    try {
      if (request.method == 'GET' && request.uri.toString() == '/v1/models') {
        res.headers.contentType = ContentType.json;
        res.write(
          jsonEncode({
            'object': 'list',
            'data': [
              {'id': model, 'object': 'model'},
            ],
          }),
        );
      } else if (request.method == 'POST' && request.uri.toString() == _chat) {
        _startup ??= _watch.elapsedMilliseconds;
        final bytes = <int>[];
        await for (final chunk in request) {
          if (bytes.length + chunk.length > 512 * 1024) {
            throw const FormatException();
          }
          bytes.addAll(chunk);
        }
        await complete(jsonDecode(utf8.decode(bytes)) as Map, response: res);
      } else {
        res.statusCode = 404;
      }
    } on Object {
      failed = true;
      try {
        res.statusCode = 400;
      } on Object {
        /* Already streaming. */
      }
    } finally {
      try {
        await res.close();
      } on Object {
        failed = true;
      }
    }
  }

  Future<void> complete(Map input, {HttpResponse? response}) async {
    if (_closed ||
        _active ||
        failed ||
        _calls >= (marker.isEmpty ? 1 : 3) ||
        input['model'] != model ||
        input['messages'] is! List ||
        !ownPort(port, uid)) {
      throw const FormatException();
    }
    final messages = input['messages'] as List;
    if (sessionMessages != null &&
        !(openClawSession
            ? openClawSessionMatches
            : ompSession
            ? ompSessionMatches
            : sessionMatches)(messages, sessionMessages!)) {
      throw const FormatException();
    }
    final question = document?.prompt ?? (marker.isEmpty ? _question : _file);
    bool containsQuestion(Object? content) =>
        content is String && content.contains(question) ||
        content is List &&
            content.whereType<Map>().any(
              (part) =>
                  part['type'] == 'text' &&
                  part['text'] is String &&
                  (part['text'] as String).contains(question),
            );
    if (!messages.any(
      (m) => m is Map && m['role'] == 'user' && containsQuestion(m['content']),
    )) {
      throw const FormatException();
    }
    for (final m in messages) {
      final content = m['content'];
      if (content != null &&
          content is! String &&
          !(content is List &&
              content.every(
                (part) =>
                    part is Map &&
                    part['type'] == 'text' &&
                    part['text'] is String,
              ))) {
        throw const FormatException();
      }
      if (_requestedRead &&
          m['role'] == 'tool' &&
          jsonEncode(content).contains(marker)) {
        _proof = true;
      }
    }
    final tools = [
      if (marker.isNotEmpty && !_proof && input['tools'] is List)
        for (final tool in (input['tools'] as List).whereType<Map>())
          if (tool['type'] == 'function' &&
              tool['function'] is Map &&
              const {'read', 'read_file'}.contains(tool['function']['name']))
            tool,
    ];
    final stream = input['stream'] == true;
    final body = utf8.encode(
      jsonEncode({
        'model': model,
        'messages': messages,
        if (tools.isNotEmpty) 'tools': tools,
        'temperature': 0,
        'max_tokens': marker.isEmpty ? 32 : 128,
        'stream': stream,
        // Ollama can otherwise spend the entire short response budget
        // on reasoning, leaving no visible answer to check.
        if (ollama) 'reasoning_effort': 'none',
        if (stream) 'stream_options': {'include_usage': true},
      }),
    );
    _calls++;
    _active = true;
    var done = false;
    final client = _client = localProviderClient(port, _timeout);
    client.connectionFactory = (_, _, _) async {
      final pending = await Socket.startConnect(
        InternetAddress.loopbackIPv4,
        port,
      );
      return ConnectionTask.fromSocket(
        pending.socket.then((socket) async {
          try {
            await checkOwnPeer(socket, port, uid: uid);
            return socket;
          } catch (_) {
            socket.destroy();
            rethrow;
          }
        }),
        pending.cancel,
      );
    };
    try {
      // A fresh inventory scan may take longer than inference. Keep its
      // time out of both the provider and agent measurements.
      if (ready != null) {
        _watch.stop();
        try {
          if (!await ready!()) throw const FormatException();
        } finally {
          _watch.start();
        }
      }
      if (_closed) throw const FormatException();
      final ok = await withHttpDeadline(client, _timeout, () async {
        final req = await client.post('127.0.0.1', port, _chat);
        req.followRedirects = false;
        req.headers.contentType = ContentType.json;
        req.contentLength = body.length;
        req.add(body);
        final result = await req.close();
        if (result.statusCode != 200) return false;
        response?.headers.contentType = stream
            ? ContentType('text', 'event-stream')
            : ContentType.json;
        if (stream) response?.bufferOutput = false;
        var count = 0;
        final data = result
            .map<List<int>>((chunk) {
              count += chunk.length;
              if (count > 1024 * 1024) throw const FormatException();
              return chunk;
            })
            .transform(utf8.decoder);
        if (stream) {
          await for (final line in data.transform(const LineSplitter())) {
            if (line.startsWith('data:')) {
              final json = line.substring(5).trim();
              // The CLI can exit (or start its next turn) on this event.
              // Settle the exchange before exposing it, regardless of EOF.
              if (json == '[DONE]') {
                done = true;
                break;
              }
              _observe(jsonDecode(json) as Map, true);
            }
            response?.writeln(line);
            if (line.isEmpty) await response?.flush();
          }
        } else {
          final json = await data.join();
          _observe(jsonDecode(json) as Map, false);
          response?.write(json);
        }
        return count > 0 && (document == null || !stream || done);
      });
      if (ok != true) throw const HttpException('Local benchmark failed');
    } finally {
      client.close(force: true);
      _active = false;
    }
    if (done) response?.write('data: [DONE]\n\n');
  }

  void _observe(Map event, bool stream) {
    if (event['error'] != null) throw const FormatException();
    if (event['usage'] case {'prompt_tokens': final int count}) {
      if (count > 0) _input = count;
    }
    final timing = event['timings'];
    if (timing is Map) {
      final speed = timing['predicted_per_second'];
      if (speed is num && speed > 0 && speed.isFinite) _rate = speed.toDouble();
    }
    final choices = event['choices'];
    if (choices is! List || choices.isEmpty) return;
    if (choices.first['finish_reason'] == 'length') failed = true;
    final msg = choices.first[stream ? 'delta' : 'message'];
    if (msg is! Map) return;
    if (msg['tool_calls'] is List) {
      for (final call in (msg['tool_calls'] as List).whereType<Map>()) {
        final fn = call['function'];
        if (fn is Map && const {'read', 'read_file'}.contains(fn['name'])) {
          _requestedRead = true;
        }
      }
    }
    final text = msg['content'];
    if (text is String && text.isNotEmpty) {
      if (stream) _first ??= _watch.elapsedMilliseconds;
      if (marker.isEmpty) answer += text;
    }
  }
}
