import 'dart:async';
import 'dart:math' as math;

typedef ProbeRequest = Future<Map?> Function(String path, [Map? body]);

const _reserve = 256;
const _maxInput = 32768;
const _warmRounds = 3;
const _refused = {'refused': 'probe'};

// Use different observations across the entire window. A short sequence
// repeated thousands of times can hide attention and prompt-cache problems.
String _observations(int first) {
  const sites = [
    'Mill Creek',
    'Pine Ridge',
    'South Fork',
    'Willow Bay',
    'East Bank',
  ];
  const notes = [
    'The water was clear after light rain. No maintenance was needed.',
    'Leaves partially covered the inlet. The crew cleared it before sampling.',
    'The backup gauge confirmed the reading within two millimetres.',
    'A brief rise followed the morning storm. Inspect the footbridge tomorrow.',
    'The solar panel was shaded at noon. Check the battery on the next visit.',
    'A fallen branch was removed from the channel downstream.',
    'The team replaced the worn scale and photographed the reference mark.',
  ];
  final text = StringBuffer();
  if (first == 0) {
    text.writeln(
      'Field survey: stream gauges and maintenance notes. Measurements are in metric units.',
    );
  }
  for (var i = first; i < first + 128; i++) {
    text.writeln(
      'Day ${1 + i ~/ 5}, ${sites[i % sites.length]} — '
      'depth ${65 + (i * 47) % 141} cm, temperature ${7 + (i * 13) % 17}.${i % 10} C. '
      '${notes[(i * 3 + i ~/ 5) % notes.length]}',
    );
  }
  return text.toString();
}

Future<List<int>> _tokens(
  ProbeRequest request,
  String text, {
  bool first = false,
}) async {
  final response = await request('/tokenize', {
    'content': text,
    'add_special': first,
  }).timeout(const Duration(seconds: 10));
  final ids = response?['tokens'];
  if (ids is! List ||
      ids.isEmpty ||
      ids.length > 65536 ||
      !ids.every((id) => id is int && id >= 0 && id <= 0x7fffffff)) {
    throw const FormatException('Invalid tokenization');
  }
  return ids.cast<int>();
}

typedef _Inputs = ({List<int> prompt, List<int> warm});

/// A single in-memory comparison shares both the challenge and the exact
/// token IDs for the long and warm requests. Only match flags leave the worker.
final class DraftChallenge {
  DraftChallenge(this.inputTokens) {
    final random = math.Random.secure();
    final numbers = <int>{};
    while (numbers.length < 3) {
      numbers.add(10000 + random.nextInt(90000));
    }
    _codes = numbers.map((n) => '$n').toList();
  }

  final int inputTokens;
  late final List<String> _codes;
  _Inputs? _inputs;

  // Constrain the shape only. All possible five-digit answers are allowed.
  static const _grammar =
      'root ::= code " " code " " code\n'
      'code ::= [0-9] [0-9] [0-9] [0-9] [0-9]';

  List<bool> _score(String content) {
    final fields = content.split(' ');
    if (fields.length != 3 ||
        fields.any((v) => !RegExp(r'^[0-9]{5}$').hasMatch(v))) {
      return List.filled(3, false);
    }
    return [for (var i = 0; i < 3; i++) fields[i] == _codes[i]];
  }
}

Future<_Inputs> _prepare(
  ProbeRequest request,
  int target,
  DraftChallenge? challenge,
) async {
  final ending = await _tokens(
    request,
    challenge != null
        ? '\n\nEnd of survey. Copy the three station codes in this order: '
              'ALPHA, BRAVO, CHARLIE. Reply with only the three five-digit numbers '
              'separated by single spaces.\nStation codes: '
        : '\n\nSummarize recurring maintenance problems in the survey and recommend next steps.\nSummary:',
  );
  if (ending.length >= target) throw const FormatException('Input too short');
  final prompt = <int>[];
  final bodyLength = target - ending.length;
  for (var block = 0; block < 16 && prompt.length < bodyLength; block++) {
    final ids = await _tokens(
      request,
      _observations(block * 128),
      first: block == 0,
    );
    prompt.addAll(ids.take(bodyLength - prompt.length));
  }
  if (prompt.length != bodyLength) {
    throw const FormatException('Input too short');
  }
  if (challenge != null) {
    // Replace small spans within the measured input. Keep all three codes
    // well clear of the final question, even on a short context.
    const names = ['ALPHA', 'BRAVO', 'CHARLIE'];
    for (var i = 0; i < names.length; i++) {
      final marker = await _tokens(
        request,
        '\n\n${names[i]} station code: ${challenge._codes[i]}\n\n',
      );
      if (marker.length > bodyLength ~/ 8) {
        throw const FormatException('Marker too long');
      }
      final middle = bodyLength * (1 + 3 * i) ~/ 8;
      final start = middle - marker.length ~/ 2;
      prompt.setRange(start, start + marker.length, marker);
    }
  }
  prompt.addAll(ending);
  final warm = await _tokens(
    request,
    'Write a detailed field guide for students measuring water quality. '
    'Include equipment, sampling technique and safety.\nField guide\n1. Equipment\n',
    first: true,
  );

  return (
    prompt: List<int>.unmodifiable(prompt),
    warm: List<int>.unmodifiable(warm),
  );
}

// Reject blank, punctuation-only and degenerate single-character output
// without requiring an English response or storing any generated text.
bool _substantive(String text) {
  final letters = RegExp(r'[\p{L}\p{N}]', unicode: true).allMatches(text);
  final first = letters.firstOrNull?[0];
  return first != null && letters.any((match) => match[0] != first);
}

Future<({double speed, List<bool>? retrieved})> _generate(
  ProbeRequest request,
  List<int> prompt,
  int count,
  Duration timeout, {
  DraftChallenge? challenge,
}) async {
  final response = await request('/completion', {
    'prompt': prompt,
    'n_predict': count,
    'ignore_eos': challenge == null,
    if (challenge != null) 'grammar': DraftChallenge._grammar,
    'temperature': 0,
    'cache_prompt': false,
    'stream': false,
  }).timeout(timeout);
  final predicted = response?['tokens_predicted'];
  final timings = response?['timings'];
  final content = response?['content'];
  if (response?['truncated'] != false ||
      response?['tokens_evaluated'] is! int ||
      response?['tokens_evaluated'] != prompt.length ||
      predicted is! int ||
      predicted <= 0 ||
      (challenge == null
          ? predicted != count
          : predicted >= count || response?['stop_type'] != 'eos') ||
      timings is! Map ||
      timings['predicted_n'] is! int ||
      timings['predicted_n'] != predicted ||
      content is! String ||
      (challenge == null ? !_substantive(content) : content.isEmpty)) {
    throw const FormatException('Incomplete generation');
  }
  final speed = timings['predicted_per_second'];
  if (speed is! num || !speed.isFinite || speed <= 0) {
    throw const FormatException('Missing generation rate');
  }
  return (speed: speed.toDouble(), retrieved: challenge?._score(content));
}

/// Exercise the requested window once, then measure three identical short
/// generations with prompt caching disabled. Never return tokens or text.
Future<Map<String, dynamic>> runDraftWorkload(
  ProbeRequest request,
  int context,
  int startupMs,
  void Function(double) progress, {
  int Function()? clockMs,
  DraftChallenge? challenge,
}) async {
  if (context <= _reserve || startupMs < 0) return _refused;
  try {
    progress(.2);
    final target = math.min(context - _reserve, _maxInput);
    if (challenge != null &&
        (challenge.inputTokens > target || challenge.inputTokens < 768)) {
      return _refused;
    }
    final inputs =
        challenge?._inputs ??
        await _prepare(request, challenge?.inputTokens ?? target, challenge);
    challenge?._inputs = inputs;
    final (:prompt, :warm) = inputs;
    if (warm.length + 64 > context) return _refused;
    progress(.3);
    final long = await _generate(
      request,
      prompt,
      challenge == null ? 24 : 48,
      const Duration(minutes: 5),
      challenge: challenge,
    );
    progress(.7);
    final elapsed = <int>[];
    final speeds = <double>[];
    final watch = Stopwatch()..start();
    int now() => clockMs?.call() ?? watch.elapsedMilliseconds;
    for (var i = 0; i < _warmRounds; i++) {
      final start = now();
      speeds.add(
        (await _generate(request, warm, 64, const Duration(minutes: 2))).speed,
      );
      elapsed.add(math.max(1, now() - start));
      progress(.7 + .3 * (i + 1) / _warmRounds);
    }
    elapsed.sort();
    speeds.sort();
    return {
      'context': context,
      'tested_tokens': prompt.length,
      'startup_ms': startupMs,
      'warm_ms': elapsed[_warmRounds ~/ 2],
      'tokens_per_second': speeds[_warmRounds ~/ 2],
      'rounds': _warmRounds,
      if (long.retrieved != null) 'retrieved': long.retrieved,
      'complete': prompt.length == context - _reserve,
    };
  } on Object {
    return _refused;
  }
}
