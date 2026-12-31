import 'dart:math' as math;

const _refused = {'refused': 'probe'};
const _warmPrompt =
    'Write a practical field guide for students measuring water quality. '
    'Include equipment, sampling technique and safety.';

String _survey(int days, List<String> codes) {
  final stations = {
    days ~/ 8: 'ALPHA station code: ${codes[0]}',
    days ~/ 2: 'BRAVO station code: ${codes[1]}',
    days - days ~/ 8: 'CHARLIE station code: ${codes[2]}',
  };
  return [
    for (var i = 0; i < days; i++) ...[
      if (stations[i] case final String marker) '\n$marker\n',
      'Day $i: stream gauge level ${40 + (i * 53) % 83} cm, stable. '
          'Inspect the intake on the next visit.',
    ],
    'Return only the five-digit station codes at ALPHA, BRAVO and CHARLIE, '
        'in that order. Separate with spaces. No other words.',
  ].join('\n');
}

bool _local(Map? response) =>
    response != null &&
    response['error'] == null &&
    response['remote_model'] == null &&
    response['remote_host'] == null;

String? _digest(Object? digest) {
  if (digest is! String) return null;
  return RegExp(r'^(?:sha256:)?([a-f0-9]{64})$').firstMatch(digest)?[1];
}

/// The caller owns a fresh local server and discards it after this pass.
/// Never send prompts to the configured provider or return generated text.
Future<Map<String, dynamic>> runOllamaWorkload({
  required Future<Map?> Function(String route, Map? body) request,
  required String model,
  required int context,
  required int smallerContext,
  required List<String> codes,
  required String digest,
  required void Function(double) progress,
}) async {
  final expected = _digest(digest);
  if (expected == null ||
      model.isEmpty ||
      smallerContext < 1024 ||
      context < smallerContext ||
      codes.length != 3 ||
      codes.toSet().length != 3 ||
      codes.any((code) => !RegExp(r'^[0-9]{5}$').hasMatch(code))) {
    return _refused;
  }

  Future<int?> activeBytes() async {
    final ps = await request(
      '/api/ps',
      null,
    ).timeout(const Duration(seconds: 10));
    final active = ps?['models'];
    if (!_local(ps) ||
        active is! List ||
        active.length != 1 ||
        active.single is! Map) {
      return null;
    }
    final row = active.single as Map;
    final bytes = row['size_vram'];
    if (!_local(row) ||
        (row['name'] ?? row['model']) != model ||
        row['model'] != null && row['model'] != model ||
        _digest(row['digest']) != expected ||
        row['context_length'] is! int ||
        row['context_length'] != context ||
        bytes is! int ||
        bytes <= 0) {
      return null;
    }
    return bytes;
  }

  Future<Map> generate(String prompt, int limit) async {
    final r = await request('/api/generate', {
      'model': model,
      'prompt': prompt,
      'think': false,
      'stream': false,
      'truncate': false,
      'keep_alive': '2m',
      'options': {
        'num_ctx': context,
        'temperature': 0,
        'num_predict': limit,
        'seed': 82,
      },
    }).timeout(const Duration(minutes: 5));
    if (r == null ||
        !_local(r) ||
        r['done'] != true ||
        r['model'] != model ||
        r['truncated'] == true) {
      throw const FormatException('Incomplete response');
    }
    final reason = r['done_reason'];
    if (prompt.isEmpty) {
      if (reason != 'load') throw const FormatException('Model did not load');
      return r;
    }
    final text = r['response'],
        count = r['eval_count'],
        ns = r['eval_duration'];
    if (text is! String ||
        text.trim().isEmpty ||
        count is! int ||
        count <= 0 ||
        count > limit ||
        ns is! int ||
        ns <= 0 ||
        reason != 'stop' && !(reason == 'length' && count == limit)) {
      throw const FormatException('Invalid generation');
    }
    return r;
  }

  try {
    final watch = Stopwatch()..start();
    await generate('', 1);
    final startup = watch.elapsedMilliseconds;
    final initial = await activeBytes();
    if (initial == null) return _refused;
    progress(.2);

    // Ollama tokenizes and templates the text. Leave headroom for both.
    // 90 observations measured 2,343 tokens on a 4,096-token Qwen trial.
    final budget = math.min(32768, smallerContext - 256);
    final days = (budget - 90) * 3 ~/ 125;
    final reply = await generate(_survey(days, codes), 48);
    final used = reply['prompt_eval_count'];
    if (reply['done_reason'] != 'stop' ||
        used is! int ||
        used < days * 10 ||
        used > budget) {
      return _refused;
    }
    final fields = (reply['response'] as String).trim().split(RegExp(r'\s+'));
    final exact =
        fields.length == 3 &&
        fields.every((s) => RegExp(r'^[0-9]{5}$').hasMatch(s));
    final retrieved = [
      for (var i = 0; i < 3; i++) exact && fields[i] == codes[i],
    ];
    progress(.7);

    final elapsed = <int>[], rates = <double>[];
    for (var i = 0; i < 3; i++) {
      watch.reset();
      final response = await generate(_warmPrompt, 64);
      elapsed.add(math.max(1, watch.elapsedMilliseconds));
      final count = response['eval_count'] as int;
      if (count < 8) return _refused;
      rates.add(count * 1e9 / (response['eval_duration'] as int));
      progress(.7 + .1 * i);
    }
    final last = await activeBytes();
    if (last == null) return _refused;
    elapsed.sort();
    rates.sort();
    progress(1);
    return {
      'context': context,
      'tested_tokens': used,
      'device': 'Ollama GPU',
      'startup_ms': startup,
      'warm_ms': elapsed[1],
      'tokens_per_second': rates[1],
      'rounds': 3,
      'complete': false,
      'retrieved': retrieved,
      'gpu_bytes': math.max(initial, last),
    };
  } on Object {
    return _refused;
  }
}
