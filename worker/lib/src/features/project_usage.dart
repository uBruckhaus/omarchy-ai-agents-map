import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;

import 'package:path/path.dart' as p;

import '../adapter_assets.g.dart';
import '../adapters.dart';
import '../scan_files.dart';
import '../session_readers.dart';

/// Token and USD cost summary captured from an assignment run.
typedef AssignmentUsage = ({
  int input,
  int cached,
  int cacheWrite,
  int output,
  double? costUsd,
  String? model,
  bool estimated,
});

/// Snapshot of recorded session costs and per-model token counts for one cwd.
typedef SessionUsageSnapshot =
    Map<String, ({double cost, Map<String, List<int>> tokens})>;

int _nonNegInt(Object? value) =>
    value is int && value >= 0 && value < 1000000000000 ? value : 0;

double? _nonNegDouble(Object? value) {
  if (value is! num) return null;
  final d = value.toDouble();
  return d.isFinite && d >= 0 && d < 1000000 ? d : null;
}

String? _canonicalCwd(String path) {
  if (path.trim().isEmpty) return null;
  try {
    return Directory(path).resolveSymbolicLinksSync();
  } on FileSystemException {
    return p.normalize(p.absolute(path));
  }
}

/// Estimates USD cost for [model] token counts using [providerFacts] prices.
double? estimateCostUsd(
  String? model, {
  required int input,
  required int cached,
  required int cacheWrite,
  required int output,
}) {
  if (model == null || model.trim().isEmpty) return null;
  final prices = providerFacts['prices'];
  if (prices is! Map) return null;
  final normalized = model.trim().toLowerCase().split('/').last;
  if (normalized.isEmpty) return null;
  final matches =
      prices.keys.whereType<String>().where(normalized.startsWith).toList()
        ..sort((a, b) => b.length.compareTo(a.length));
  if (matches.isEmpty) return null;
  final row = prices[matches.first];
  if (row is! List || row.length < 5) return null;
  final total =
      (input * (row[1] as num) +
          output * (row[2] as num) +
          cached * (row[3] as num) +
          cacheWrite * (row[4] as num)) /
      1000000.0;
  return total.isFinite && total >= 0 ? total : null;
}

String? _extractModel(Map payload, Map event, String? fallbackModel) {
  final direct = payload['model'] ?? event['model'];
  if (direct is String && direct.trim().isNotEmpty) return direct.trim();
  final mu = payload['modelUsage'] ?? event['modelUsage'];
  if (mu is Map && mu.isNotEmpty) {
    final first = mu.keys.first;
    if (first is String && first.trim().isNotEmpty) return first.trim();
  }
  return fallbackModel?.trim().isNotEmpty == true
      ? fallbackModel!.trim()
      : null;
}

AssignmentUsage? _fromUsageMap(Map usage, {double? costUsd, String? model}) {
  final cachedRead = _nonNegInt(
    usage['cache_read_input_tokens'] ??
        usage['cached_input_tokens'] ??
        usage['cachedContentTokenCount'] ??
        usage['cache_read_tokens'] ??
        usage['cached'],
  );
  final rawInput = _nonNegInt(
    usage['input_tokens'] ??
        usage['prompt_tokens'] ??
        usage['promptTokenCount'] ??
        usage['input'],
  );
  // Codex includes cached_input_tokens inside input_tokens; normalize cleanly.
  final input =
      usage.containsKey('cached_input_tokens') && rawInput >= cachedRead
      ? rawInput - cachedRead
      : rawInput;
  final cacheWrite = _nonNegInt(
    usage['cache_creation_input_tokens'] ??
        usage['cache_write_input_tokens'] ??
        usage['cache_write_tokens'],
  );
  final output = _nonNegInt(
    usage['output_tokens'] ??
        usage['completion_tokens'] ??
        usage['candidatesTokenCount'] ??
        usage['output'],
  );
  if (input == 0 &&
      cachedRead == 0 &&
      cacheWrite == 0 &&
      output == 0 &&
      costUsd == null) {
    return null;
  }
  final resolvedCost =
      costUsd ??
      estimateCostUsd(
        model,
        input: input,
        cached: cachedRead,
        cacheWrite: cacheWrite,
        output: output,
      );
  return (
    input: input,
    cached: cachedRead,
    cacheWrite: cacheWrite,
    output: output,
    costUsd: resolvedCost,
    model: model,
    estimated: costUsd == null && resolvedCost != null,
  );
}

/// Extracts token counts and cost from a structured agent JSON event, or `null`.
AssignmentUsage? usageFromEvent(Map event, {String? fallbackModel}) {
  final payload = event['result'] is Map ? event['result'] as Map : event;
  final model = _extractModel(payload, event, fallbackModel);
  final costUsd =
      _nonNegDouble(payload['total_cost_usd'] ?? payload['cost_usd']) ??
      _nonNegDouble(event['total_cost_usd'] ?? event['cost_usd']);
  final rawUsage =
      payload['usage'] ??
      payload['token_usage'] ??
      payload['usageMetadata'] ??
      payload['stats'] ??
      event['usage'] ??
      event['token_usage'] ??
      event['usageMetadata'];
  if (rawUsage is Map) {
    return _fromUsageMap(rawUsage, costUsd: costUsd, model: model);
  }
  if (costUsd != null) {
    return (
      input: 0,
      cached: 0,
      cacheWrite: 0,
      output: 0,
      costUsd: costUsd,
      model: model,
      estimated: false,
    );
  }
  return null;
}

/// Parses structured usage/cost from agent stdout JSON or JSONL lines.
AssignmentUsage? parseAssignmentUsage(String text, {String? fallbackModel}) {
  AssignmentUsage? finalResult;
  var sumInput = 0;
  var sumCached = 0;
  var sumCacheWrite = 0;
  var sumOutput = 0;
  var sumCost = 0.0;
  var hasSumCost = false;
  var anyEstimated = false;
  var seenParts = 0;
  String? model = fallbackModel?.trim().isNotEmpty == true
      ? fallbackModel!.trim()
      : null;

  for (final line in const LineSplitter().convert(text)) {
    final trimmed = line.trim();
    if (!trimmed.startsWith('{')) continue;
    final Object? decoded;
    try {
      decoded = jsonDecode(trimmed);
    } on FormatException {
      continue;
    }
    if (decoded is! Map) continue;
    final parsed = usageFromEvent(decoded, fallbackModel: model);
    if (parsed == null) continue;
    if (parsed.model != null) model = parsed.model;
    final kind = '${decoded['type'] ?? decoded['event'] ?? ''}';
    if (kind == 'result') {
      finalResult = parsed;
      continue;
    }
    seenParts++;
    sumInput += parsed.input;
    sumCached += parsed.cached;
    sumCacheWrite += parsed.cacheWrite;
    sumOutput += parsed.output;
    if (parsed.costUsd != null) {
      sumCost += parsed.costUsd!;
      hasSumCost = true;
      anyEstimated = anyEstimated || parsed.estimated;
    }
  }

  if (finalResult != null) return finalResult;
  if (seenParts == 0) return null;
  final costUsd = hasSumCost
      ? sumCost
      : estimateCostUsd(
          model,
          input: sumInput,
          cached: sumCached,
          cacheWrite: sumCacheWrite,
          output: sumOutput,
        );
  return (
    input: sumInput,
    cached: sumCached,
    cacheWrite: sumCacheWrite,
    output: sumOutput,
    costUsd: costUsd,
    model: model,
    estimated: !hasSumCost ? costUsd != null : anyEstimated,
  );
}

/// Captures current agent session token counts and reported costs matching [cwd].
SessionUsageSnapshot snapshotSessionUsage(
  ScanFiles files,
  Adapter adapter,
  String cwd,
) {
  if (adapter.table('sessions').isEmpty) return const {};
  final target = _canonicalCwd(cwd);
  if (target == null) return const {};
  final sessions = SessionReaders(files).read(adapter);
  final out = <String, ({double cost, Map<String, List<int>> tokens})>{};
  for (final entry in sessions.entries) {
    final s = entry.value;
    final scwd = _canonicalCwd(s.cwd);
    if (scwd == null || scwd != target) continue;
    out[entry.key] = (
      cost: s.cost,
      tokens: {for (final t in s.tokens.entries) t.key: List<int>.of(t.value)},
    );
  }
  return out;
}

/// Computes token and USD cost delta between [before] and [after] snapshots.
AssignmentUsage? diffSessionUsage(
  SessionUsageSnapshot before,
  SessionUsageSnapshot after, {
  String? sessionId,
}) {
  var totalInput = 0;
  var totalCached = 0;
  var totalCacheWrite = 0;
  var totalOutput = 0;
  var directCost = 0.0;
  var estimatedCost = 0.0;
  var anyEstimated = false;
  var anyCost = false;
  String? primaryModel;
  var maxModelTokens = 0;

  for (final entry in after.entries) {
    if (sessionId != null && entry.key != sessionId) continue;
    final prev = before[entry.key];
    final next = entry.value;
    final costDelta = math.max(0.0, next.cost - (prev?.cost ?? 0.0));
    if (costDelta > 0) {
      directCost += costDelta;
      anyCost = true;
    }
    var sessionNeedEstimate = costDelta == 0;
    for (final tok in next.tokens.entries) {
      final prevCounts = prev?.tokens[tok.key] ?? const [0, 0, 0, 0];
      final dIn = math.max(0, tok.value[0] - prevCounts[0]);
      final dOut = math.max(0, tok.value[1] - prevCounts[1]);
      final dCached = math.max(0, tok.value[2] - prevCounts[2]);
      final dWrite = math.max(0, tok.value[3] - prevCounts[3]);
      final count = dIn + dOut + dCached + dWrite;
      if (count <= 0) continue;
      totalInput += dIn;
      totalOutput += dOut;
      totalCached += dCached;
      totalCacheWrite += dWrite;
      if (count > maxModelTokens) {
        maxModelTokens = count;
        primaryModel = tok.key;
      }
      if (sessionNeedEstimate) {
        final est = estimateCostUsd(
          tok.key,
          input: dIn,
          cached: dCached,
          cacheWrite: dWrite,
          output: dOut,
        );
        if (est != null) {
          estimatedCost += est;
          anyEstimated = true;
          anyCost = true;
        }
      }
    }
  }

  if (totalInput == 0 &&
      totalCached == 0 &&
      totalCacheWrite == 0 &&
      totalOutput == 0 &&
      !anyCost) {
    return null;
  }
  return (
    input: totalInput,
    cached: totalCached,
    cacheWrite: totalCacheWrite,
    output: totalOutput,
    costUsd: anyCost ? directCost + estimatedCost : null,
    model: primaryModel,
    estimated: anyEstimated && directCost == 0,
  );
}
