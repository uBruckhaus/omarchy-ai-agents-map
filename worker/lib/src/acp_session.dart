part of 'agent_benchmark.dart';

/// A completed turn without visible text cannot be timed as a reply.
final class NoSessionReply implements Exception {
  const NoSessionReply();
}

/// One new ACP session over the sandbox's stdio. The client offers neither
/// filesystem nor terminal capabilities and never accepts server requests.
final class AcpSession {
  AcpSession(this._input, this._lines);

  final IOSink _input;
  final StreamIterator<String> _lines;
  int _id = 0;
  String? _session;

  Future<Map> _call(String method, Map params, [StringBuffer? reply]) async {
    final id = ++_id;
    _input.writeln(
      jsonEncode({
        'jsonrpc': '2.0',
        'id': id,
        'method': method,
        'params': params,
      }),
    );
    await _input.flush().timeout(const Duration(seconds: 5));
    while (await _lines.moveNext()) {
      final event = jsonDecode(_lines.current) as Map;
      if (event['jsonrpc'] != '2.0' || event.containsKey('error')) {
        throw const FormatException();
      }
      if (event.containsKey('id')) {
        if (event['id'] != id ||
            event.containsKey('method') ||
            event['result'] is! Map) {
          throw const FormatException();
        }
        return event['result'] as Map;
      }
      final data = event['params'];
      if (event['method'] != 'session/update' ||
          _session == null ||
          data is! Map ||
          data['sessionId'] != _session) {
        throw const FormatException();
      }
      final update = data['update'] as Map;
      switch (update['sessionUpdate']) {
        case 'agent_message_chunk':
          final content = update['content'];
          if (reply == null ||
              content is! Map ||
              content['type'] != 'text' ||
              content['text'] is! String) {
            throw const FormatException();
          }
          reply.write(content['text']);
        case 'available_commands_update' ||
            'config_option_update' ||
            'session_info_update' ||
            'usage_update' ||
            'current_mode_update':
          break;
        default:
          throw const FormatException();
      }
    }
    throw const FormatException();
  }

  Future<String> prompt(String text) async {
    if (_session == null) {
      final hello = await _call('initialize', {
        'protocolVersion': 1,
        'clientCapabilities': {},
      });
      if (hello['protocolVersion'] != 1) throw const FormatException();
      final session = await _call('session/new', {
        'cwd': '/project',
        'mcpServers': [],
      });
      final sid = session['sessionId'];
      if (sid is! String || sid.trim().isEmpty || sid.length > 256) {
        throw const FormatException();
      }
      _session = sid;
    }
    final reply = StringBuffer();
    final result = await _call('session/prompt', {
      'sessionId': _session,
      'prompt': [
        {'type': 'text', 'text': text},
      ],
    }, reply);
    final answer = reply.toString().trim();
    if (result['stopReason'] != 'end_turn') throw const FormatException();
    if (answer.isEmpty) throw const NoSessionReply();
    return answer;
  }
}

/// OpenClaw adds a runtime message and a timestamped sender header per turn.
/// Recognize only that envelope. Compare the remaining text and roles exactly.
final _sender = RegExp(
  r'^\[[A-Za-z]{3} [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC\] ' +
      RegExp.escape(
        'Conversation info: ⟦openclaw:ctx⟧\n```json\n'
        '{"sender":{"id":"gateway-owner"}}\n```\n\n',
      ),
);

bool openClawSessionMatches(List messages, List<String> history) {
  final normalized = <Map>[];
  var index = messages.firstOrNull is Map && messages.first['role'] == 'system'
      ? 1
      : 0;
  for (var i = 0; i < history.length; i++) {
    if (i.isEven) {
      if (index >= messages.length) return false;
      final context = messages[index++];
      if (context is! Map ||
          context['role'] != 'user' ||
          !(_text(
                context['content'],
              )?.startsWith('OpenClaw runtime context:\n') ??
              false)) {
        return false;
      }
    }
    if (index >= messages.length) return false;
    final m = messages[index++];
    if (m is! Map) return false;
    final text = _text(m['content']);
    if (text == null) return false;
    normalized.add({
      'role': m['role'],
      'content': i.isEven ? text.replaceFirst(_sender, '') : text,
    });
  }
  return index == messages.length && sessionMatches(normalized, history);
}
