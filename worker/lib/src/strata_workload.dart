import 'dart:math' as math;

const _refused = {'refused': 'probe'};
const _limit = 32;
const _warmPrompt =
    'Write a practical field guide for students measuring water quality. '
    'Include equipment, sampling technique and safety.';
final _code = RegExp(r'^[0-9]{5}$');

String _survey(List<String> codes) {
  final stations = {
    5: 'ALPHA station code: ${codes[0]}',
    20: 'BRAVO station code: ${codes[1]}',
    35: 'CHARLIE station code: ${codes[2]}',
  };
  return [
    for (var i = 0; i < 40; i++) ...[
      if (stations[i] case final String marker) '\n$marker\n',
      'Day $i: stream gauge level ${40 + (i * 53) % 83} cm, stable. '
          'Inspect the intake on the next visit.',
    ],
    'Return only the five-digit station codes at ALPHA, BRAVO and CHARLIE, '
        'in that order. Separate with spaces. No other words.',
  ].join('\n');
}

bool _positive(Object? value) => value is num && value.isFinite && value > 0;

/// One capped sample on a fresh isolated server owned by the caller.
/// The caller measures startup through readiness and compares both rows.
Future<Map<String, dynamic>> runStrataWorkload({
  required Future<Map?> Function(String route, Map? body) request,
  required String model,
  required int context,
  required int resident,
  required String kv,
  required List<String> codes,
  required void Function(double) progress,
}) async {
  if (model.isEmpty ||
      kv.isEmpty ||
      resident <= 0 ||
      context <= _limit ||
      codes.length != 3 ||
      codes.toSet().length != 3 ||
      !codes.every(_code.hasMatch)) {
    return _refused;
  }

  Future<Map> call(String route, [Map? body]) async {
    final result = await request(
      route,
      body,
    ).timeout(const Duration(minutes: 1));
    if (result == null ||
        result['error'] != null ||
        result['truncated'] == true) {
      throw const FormatException('Incomplete response');
    }
    return result;
  }

  Future<int?> generation() async {
    final health = await call('/health');
    if (health['service'] != 'strata' ||
        health['loaded'] != true ||
        health['model'] != model ||
        health['max_context'] != context) {
      return null;
    }
    final engine = (await call('/metrics'))['engine'];
    if (engine is! Map ||
        engine['context'] != context ||
        engine['max_context'] != context ||
        engine['kv'] != kv ||
        // Strata reports zero when the entire window fits in VRAM.
        // For a larger window that would mean streaming was disabled.
        (engine['kv_resident'] != resident &&
            !(resident == context && engine['kv_resident'] == 0)) ||
        !_positive(engine['expert_cache_mib']) ||
        !_positive(engine['vram_free_mib'])) {
      return null;
    }
    final gen = engine['gen'];
    return gen is int && gen > 0 ? gen : null;
  }

  Map body(String prompt) => {
    'model': model,
    'messages': [
      {'role': 'user', 'content': prompt},
    ],
    'max_tokens': _limit,
    'temperature': 0,
    'stream': false,
    'reasoning_effort': 'none',
  };

  Future<({String text, int input, double rate})> generate(
    Map chat, {
    required bool warm,
  }) async {
    final result = await call('/v1/chat/completions', chat);
    final choices = result['choices'] as List;
    final choice = choices.single as Map;
    final text = (choice['message'] as Map)['content'];
    final reason = choice['finish_reason'];
    final usage = result['usage'] as Map;
    final timings = result['timings'] as Map;
    final input = usage['prompt_tokens'] as int;
    final output = usage['completion_tokens'] as int;
    final cached = timings['cache_n'] as int;
    final processed = timings['prompt_n'] as int;
    final rate = timings['predicted_per_second'] as num;
    // Strata may reuse the beginning of a repeated warm request.
    if (result['model'] != model ||
        text is! String ||
        text.trim().isEmpty ||
        reason != 'stop' && !(warm && reason == 'length' && output == _limit) ||
        input <= 0 ||
        input + _limit > context ||
        output <= 0 ||
        output > _limit ||
        warm && output < 8 ||
        usage['total_tokens'] != input + output ||
        cached < 0 ||
        processed <= 0 ||
        cached + processed != input ||
        timings['predicted_n'] != output ||
        !_positive(timings['prompt_ms']) ||
        !_positive(timings['predicted_ms']) ||
        !_positive(rate)) {
      throw const FormatException('Invalid generation');
    }
    return (text: text, input: input, rate: rate.toDouble());
  }

  try {
    final initial = await generation();
    if (initial == null) return _refused;
    progress(.1);
    final survey = body(_survey(codes));
    final tokenizer = await call('/tokenize', survey);
    final count = tokenizer['count'] as int;
    if (count <= 0 || count > 2048 || count + _limit > context) return _refused;
    final answer = await generate(survey, warm: false);
    if (answer.input != count) return _refused;
    final fields = answer.text.trim().split(RegExp(r'\s+'));
    final exact = fields.length == 3 && fields.every(_code.hasMatch);
    final retrieved = [
      for (var i = 0; i < 3; i++) exact && fields[i] == codes[i],
    ];
    progress(.6);

    final elapsed = <int>[], rates = <double>[];
    int? warmInput;
    for (var i = 0; i < 3; i++) {
      final watch = Stopwatch()..start();
      final response = await generate(body(_warmPrompt), warm: true);
      elapsed.add(math.max(1, watch.elapsedMilliseconds));
      warmInput ??= response.input;
      if (response.input != warmInput) return _refused;
      rates.add(response.rate);
      progress(.7 + .1 * i);
    }
    if (await generation() != initial) return _refused;
    elapsed.sort();
    rates.sort();
    progress(1);
    return {
      'context': context,
      'tested_tokens': count,
      'device': 'Strata GPU',
      'startup_ms': 0,
      'warm_ms': elapsed[1],
      'tokens_per_second': rates[1],
      'rounds': 3,
      'complete': false,
      'retrieved': retrieved,
    };
  } on Object {
    return _refused;
  }
}
