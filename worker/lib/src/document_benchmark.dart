import 'dart:math';

typedef DocumentTask = ({String prompt, String expected});
typedef DocumentScore = Map<String, dynamic>;

/// Use the same synthetic shift log in both paths. Only the three random
/// markers vary, so the model cannot answer from a previous trial.
DocumentTask _log(int lines) {
  final random = Random.secure();
  final codes = <int>{};
  while (codes.length < 3) {
    codes.add(10000 + random.nextInt(90000));
  }
  final entries = {
    lines ~/ 10: 'ALPHA',
    lines ~/ 2: 'BRAVO',
    lines * 9 ~/ 10: 'CHARLIE',
  };
  final log = StringBuffer();
  var next = 0;
  for (var i = 0; i < lines; i++) {
    if (entries[i] case final name?) {
      log.writeln('$name station code: ${codes.elementAt(next++)}');
    }
    log.writeln(
      'Day $i: stream gauge level ${40 + i * 53 % 83} cm, stable. Inspect the intake on the next visit.',
    );
  }
  log.write(
    'Return only the five-digit station codes at ALPHA, BRAVO and CHARLIE, in that order. Separate with spaces. No other words.',
  );
  return (prompt: log.toString(), expected: codes.join(' '));
}

/// Each stage has its own minimum budget to leave room for CLI instructions.
/// The count from the server includes those instructions. Never infer the
/// usable window from the length of the synthetic text.
Future<DocumentScore> runDocuments({
  required int context,
  required Future<DocumentScore> Function(DocumentTask, bool) measure,
  required void Function(double) progress,
  Duration cooldown = const Duration(seconds: 2),
}) async {
  final samples = <DocumentScore>[];
  const sizes = [40, 120, 240];
  final previous = <String, int>{};
  for (var i = 0; i < sizes.length; i++) {
    if (context < (8192 << i)) break;
    final task = _log(sizes[i]);
    final row = <String, dynamic>{};
    String? advice;
    for (var j = 0; j < 2; j++) {
      if (j == 0) await Future<void>.delayed(cooldown);
      final agent = (i + j).isOdd;
      final key = agent ? 'agent_run' : 'direct';
      final score = await measure(task, agent);
      row[key] = score;
      final input = score['input'];
      if (input is! int ||
          input <= (previous[key] ?? 0) ||
          score['error'] == true) {
        advice = 'incomplete';
      } else if (input + 32 > context) {
        if (advice != 'incomplete') advice = 'context';
      } else if (score['correct'] != true) {
        advice ??= 'accuracy';
      } else {
        previous[key] = input;
      }
      progress((2 * i + j + 1) / 6);
    }
    samples.add(row);
    if (advice != null) {
      return {
        'documents': samples,
        'documents_passed': false,
        'advice': advice,
      };
    }
  }
  return {
    'documents': samples,
    'documents_passed': samples.length == sizes.length,
    if (samples.length != sizes.length) 'advice': 'context',
  };
}
