part of 'agent_benchmark.dart';

String? _text(Object? content) => switch (content) {
  String text => text,
  [{'type': 'text', 'text': final String text}] => text,
  _ => null,
};

/// An ephemeral process must retain the previous prompts and replies. A new
/// process, a reset conversation or a re-ordered history is not a warm turn.
bool sessionMatches(List messages, List<String> history) {
  final start = switch (messages.firstOrNull) {
    {'role': 'system'} => 1,
    _ => 0,
  };
  if (history.length.isEven || messages.length != start + history.length) {
    return false;
  }
  for (var i = 0; i < history.length; i++) {
    final message = messages[i + start];
    if (message is! Map ||
        message['role'] != (i.isEven ? 'user' : 'assistant') ||
        _text(message['content'])?.trim() != history[i]) {
      return false;
    }
  }
  return true;
}

/// Oh My Pi prepends its date and isolated working directory to the first
/// prompt. Accept just that known text block and check the entire transcript.
bool ompSessionMatches(List messages, List<String> history) {
  final first =
      messages.firstOrNull is Map && messages.first['role'] == 'system' ? 1 : 0;
  if (messages.length <= first) return false;
  final user = messages[first];
  if (user case {
    'role': 'user',
    'content': [
      {'type': 'text', 'text': final String reminder},
      {'type': 'text', 'text': final String prompt},
    ],
  }) {
    if (!RegExp(
      r"^<system-reminder>\nToday: \d{4}-\d\d-\d\d; current working directory: "
      r"'/project'\. Do not repeat this information in your reply\.\n</system-reminder>$",
    ).hasMatch(reminder)) {
      return false;
    }
    return sessionMatches([
      if (first == 1) messages.first,
      {'role': 'user', 'content': prompt},
      ...messages.skip(first + 1),
    ], history);
  }
  return sessionMatches(messages, history);
}

/// Pi's prompt response acknowledges scheduling only. Wait for the settled
/// event to rule out automatic continuation and read the completed message.
Future<String> piReply(
  StreamIterator<String> lines,
  String id,
  String prompt,
  String model, {
  bool omp = false,
}) async {
  var accepted = false, submitted = false, ended = false;
  var completed = false;
  String? answer;
  while (await lines.moveNext()) {
    final event = jsonDecode(lines.current) as Map;
    if (omp && event['aborted'] == true) throw const FormatException();
    switch (event['type']) {
      case 'response':
        if (accepted ||
            event['id'] != id ||
            event['command'] != 'prompt' ||
            event['success'] != true ||
            (omp
                ? event['data'] != null
                : event['data']?['disposition'] != 'started')) {
          throw const FormatException();
        }
        accepted = true;
      case 'message_end':
        final msg = event['message'] as Map;
        if (!accepted || ended) throw const FormatException();
        switch (msg['role']) {
          case 'system':
            if (submitted) throw const FormatException();
          case 'user':
            if (submitted || _text(msg['content']) != prompt) {
              throw const FormatException();
            }
            submitted = true;
          case 'assistant':
            if (!submitted ||
                answer != null ||
                msg['model'] != model ||
                msg['stopReason'] != 'stop') {
              throw const FormatException();
            }
            answer = _text(msg['content'])?.trim();
            if (answer == null || answer.isEmpty) throw const FormatException();
          default:
            throw const FormatException();
        }
      case 'agent_end':
        if (ended ||
            answer == null ||
            (omp
                ? event['isTerminal'] != true || event['willRetry'] == true
                : event['willRetry'] != false)) {
          throw const FormatException();
        }
        ended = true;
      case 'prompt_result':
        // Oh My Pi ties the result to the original RPC request ID.
        if (!omp ||
            !ended ||
            completed ||
            event['id'] != id ||
            event['agentInvoked'] != true ||
            event['status'] != 'completed' ||
            event['sessionSettled'] != true) {
          throw const FormatException();
        }
        completed = true;
      case 'session_settled':
        if (!omp || !completed || answer == null) throw const FormatException();
        return answer;
      case 'agent_settled':
        if (omp || !ended || event['aborted'] != false || answer == null) {
          throw const FormatException();
        }
        return answer;
      case 'tool_execution_start' || 'auto_retry_start' || 'error':
        throw const FormatException();
    }
  }
  throw const FormatException();
}

/// One isolated agent session, a single private socket and three individually
/// timed, independently verified requests. No conversation is saved.
Future<Map<String, dynamic>> runBenchmarkSession({
  required String agent,
  required String program,
  required String home,
  required String socket,
  required String model,
  required int context,
  required int port,
  required int uid,
  required bool ollama,
  required Future<bool> Function() ready,
  required void Function(double) progress,
}) async {
  final random = Random.secure();
  final codes = <int>{};
  while (codes.length < 3) {
    codes.add(10000 + random.nextInt(90000));
  }
  final history = <String>[];
  final turns = <Map<String, dynamic>>[];
  final server = await HttpServer.bind(
    InternetAddress(socket, type: InternetAddressType.unix),
    0,
  );
  Process? child;
  StreamIterator<String>? events;
  BenchmarkRun? active;
  AcpSession? acp;
  var failed = false;
  server.listen(
    (request) async {
      final run = active;
      if (run == null) {
        failed = true;
        request.response.statusCode = 400;
        await request.response.close();
        return;
      }
      await run.handle(request);
    },
    onError: (Object _) {
      failed = true;
    },
  );
  try {
    for (final code in codes) {
      final task = (
        prompt: 'Reply with the number $code only.',
        expected: '$code',
      );
      history.add(task.prompt);
      final run = active = BenchmarkRun(
        port,
        uid,
        model,
        ollama: ollama,
        ready: ready,
        document: task,
        sessionMessages: List.unmodifiable(history),
        openClawSession: agent == 'openclaw',
        ompSession: agent == 'omp',
      );
      if (child == null) {
        child = await launchBenchmarkAgent(
          agent: agent,
          program: program,
          home: home,
          socket: socket,
          model: model,
          context: context,
          marker: '',
          prompt: '',
          session: true,
        );
        // A process that exits between prompts can fail the sink outside
        // the awaited flush. Observe the error before the first write.
        child.stdin.done.then<void>(
          (_) {},
          onError: (Object _) {
            failed = true;
          },
        );
        child.stderr.drain<void>().ignore();
        var bytes = 0;
        events = StreamIterator(
          child.stdout
              .map<List<int>>((chunk) {
                bytes += chunk.length;
                if (bytes > 1024 * 1024) throw const FormatException();
                return chunk;
              })
              .transform(utf8.decoder)
              .transform(const LineSplitter()),
        );
      }
      final String answer;
      const limit = Duration(seconds: 60);
      if (agent == 'pi' || agent == 'omp') {
        final id = turns.length.toString();
        child.stdin.writeln(
          jsonEncode({'id': id, 'type': 'prompt', 'message': task.prompt}),
        );
        await child.stdin.flush().timeout(const Duration(seconds: 5));
        answer = await piReply(
          events!,
          id,
          task.prompt,
          model,
          omp: agent == 'omp',
        ).timeout(limit);
      } else {
        acp ??= AcpSession(child.stdin, events!);
        answer = await acp.prompt(task.prompt).timeout(limit);
      }
      final row = run.score(answer);
      run.close();
      active = null;
      if (failed || row['error'] == true || answer != run.answer.trim()) {
        throw const FormatException();
      }
      if (turns.isNotEmpty) row.remove('startup_ms');
      turns.add(row);
      history.add(answer);
      progress(.08 + .92 * turns.length / 3);
    }
    return {
      'agent': agent,
      'model': model,
      'goal': 'session',
      'turns': turns,
      'advice': turns.every((t) => t['correct'] == true) ? 'keep' : 'accuracy',
    };
  } on NoSessionReply {
    return {'refused': 'no_reply'};
  } on Object {
    return {'refused': 'failed'};
  } finally {
    active?.close();
    child?.kill(ProcessSignal.sigkill);
    try {
      await child?.stdin.close();
    } on Object {
      // The child's read end can already have gone away.
    }
    await server.close(force: true);
    await events?.cancel();
    await child?.exitCode;
  }
}
