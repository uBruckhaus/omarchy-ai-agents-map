import 'dart:io';
import 'adapters.dart';
import 'agent_details.dart';
import 'benchmark_cli.dart' show dshBenchmarkModules;
import 'connect_apply.dart';
import 'dsh_profile.dart';
import 'map_graph.dart' show splitModel;
import 'model_guard.dart';
import 'provider_config.dart';
import 'provider_config_files.dart';
import 'provider_scans.dart';
import 'provider_ops.dart' show portOf, ownPort, httpJson;
import 'read_service.dart';
import 'scan_files.dart';

/// The worker receives identifiers only. Local inventory determines which
/// lines exist. Never accept a URL, settings path or model from a caller.
Future<Map<String, dynamic>> diagnoseSetup(
  ReadService reads,
  Map params,
) async {
  final key = params['key'], selected = params['agent'];
  if (key is! String ||
      params.keys.any((k) => k != 'key' && k != 'agent') ||
      params.containsKey('agent') &&
          (selected is! String || selected.isEmpty)) {
    throw const FormatException('Invalid setup request');
  }
  final scans = ProviderScans(reads.files);
  final runtimes = scans.scan();
  final rt = runtimes.where((r) => r.installed && r.key == key).firstOrNull;
  if (rt == null) throw const FormatException('Unknown local provider');
  final paths = <Map<String, dynamic>>[];
  final shared = <String>{};
  final chat = <Map>{};
  // Match InventoryReader.collect without collecting or remembering unrelated
  // MCP servers, skills and folders. Keep distinct aliases of a provider.
  for (final agent in reads.catalog.scan().where((a) => a.installed)) {
    final adapter = agent.adapter;
    final details = adapter.table('details');
    final reader =
        details['reader'] ?? (details['hook'] == true ? adapter.command : '');
    if (!const {
      'pi',
      'hermes',
      'dsh',
      'opencode',
      'openclaw',
      'goose',
      'crush',
      'claude',
      'codex',
      'lmstudio-app',
    }.contains(reader)) {
      continue;
    }
    final info = reads.details.read(adapter);
    late final dshProgram = reads.catalog.resolveProgram(adapter);
    late final supportsRelay =
        agent.command != 'dsh' ||
        dshProgram != null &&
            dshBenchmarkModules(reads.files.identity.home, dshProgram) != null;
    late final floor = adapter.command == 'hermes'
        ? _hermesMinimum(reads, adapter)
        : null;
    for (final provider in info.providers) {
      if (localRuntime(provider, runtimes) != rt) continue;
      shared.add(agent.command);
      if (selected != null && selected != agent.command) continue;
      if (paths.length >= 100) continue;
      final path = setupBinding(
        reads.files,
        adapter,
        provider,
        info,
        minimum: floor,
      );
      paths.add(path);
      final endpoint = parseEndpoint(provider['endpoint']);
      if (endpoint?.path == '/v1' &&
          endpoint?.scheme == 'http' &&
          supportsRelay) {
        chat.add(path);
      }
    }
  }
  if (selected != null && paths.isEmpty) {
    throw const FormatException('Agent is no longer connected');
  }
  paths.sort(
    (a, b) => a['active'] == b['active']
        ? 0
        : a['active'] == true
        ? -1
        : 1,
  );
  if (paths.isNotEmpty && configurable(rt.key)) {
    final files = reads.files;
    final store = ProviderConfigFiles(
      files,
      ConfigFiles(files.posix, files.identity.home),
    );
    final facts = await store.collect(rt);
    var states = <String, String>{};
    final liveContexts = <String, int>{};
    // The configuration inventory groups sleeping and loading servers
    // together. Only mark a model loaded on an explicit positive reading.
    if (rt.running &&
        Platform.isLinux &&
        paths.any((p) => p['model'] != '') &&
        const {'llamacpp', 'jan'}.contains(rt.key)) {
      try {
        states = await GpuUsage(files, scans).loadedModels(rt);
        if (rt.key == 'llamacpp' && states.isEmpty) {
          final single = await _standalone(rt, files.posix.uid);
          if (single != null) {
            states[single.name.toLowerCase()] = 'loaded';
            if (single.context case final limit?) {
              liveContexts[single.name] = limit;
            }
          }
        }
      } on Object {
        // A stopped or unreachable endpoint leaves live status unknown.
      }
    } else {
      for (final model in (facts['models'] as List).whereType<Map>()) {
        if (model['loaded'] == true) {
          states[(model['name'] as String).toLowerCase()] = 'loaded';
        }
      }
    }
    if (rt.key == 'ollama' &&
        rt.running &&
        Platform.isLinux &&
        paths.any((p) => p['agent'] == 'opencode' && p['active'] == true)) {
      try {
        final data = await httpJson(portOf(rt), '/api/ps', files.posix.uid);
        if (data is Map && data['models'] is List) {
          for (final row in (data['models'] as List).whereType<Map>()) {
            final limit = _positive(row['context_length']);
            if (row['name'] is String &&
                limit != null &&
                row['remote_host'] == null &&
                row['remote_model'] == null) {
              liveContexts[row['name']] = limit;
            }
          }
        }
      } on Object {
        // Keep unknown limits unset if the provider stops during inspection.
      }
    }
    for (final path in paths) {
      addSetupLimits(path, rt, facts, states);
      if (path['agent'] == 'opencode' &&
          path['agent_ctx'] == null &&
          path['loaded'] == true &&
          liveContexts.containsKey(path['model'])) {
        path['provider_ctx'] = liveContexts[path['model']];
      }
      if (Platform.isLinux &&
          chat.contains(path) &&
          benchmarkPath(path, rt) &&
          File('/usr/bin/bwrap').existsSync() &&
          File('/usr/bin/socat').existsSync() &&
          ownPort(portOf(rt), files.posix.uid)) {
        path['benchmark'] = true;
      }
    }
  }
  return {'paths': paths, 'shared': shared.toList()..sort()};
}

int? _positive(dynamic n) => n is int && n > 0 && n <= 0x7fffffff ? n : null;

/// Recognize the upstream Linux install only when the discovered CLI leads
/// to this exact tree. Never execute Python or infer a floor from the version.
int? _hermesMinimum(ReadService reads, Adapter adapter) {
  const location = '~/.hermes/hermes-agent';
  if (!Platform.isLinux || adapter.facts['program_dir'] != location) {
    return null;
  }
  final files = reads.files;
  final root = files.expand(location);
  final program = reads.catalog.resolveProgram(adapter);
  if (program == null) return null;
  String? source(String path, int limit) {
    final stat = files.metadata.lstatFull(path);
    if (stat == null ||
        stat.mode & 0x12 != 0 ||
        File(path).resolveSymbolicLinksSync() != path) {
      return null;
    }
    return files.text(path, limit: limit);
  }

  try {
    final entry = '$root/.hermes/bin/hermes';
    if (File(program).resolveSymbolicLinksSync() != entry &&
        source(program, 4096)?.trim() != '#!/bin/sh\nexec $entry "\$@"') {
      return null;
    }
    if (source(entry, 16384) == null) return null;
    final check = source('$root/agent/agent_init.py', 256 * 1024);
    if (check == null ||
        !check.contains(
          'if _ctx and _ctx < MINIMUM_CONTEXT_LENGTH and not _allow_lmstudio_explicit_below_floor:',
        ) ||
        !check.contains('_ctx = max(_ctx or 0, agent._ollama_num_ctx)')) {
      return null;
    }
    final metadata = source('$root/agent/model_metadata.py', 256 * 1024);
    if (metadata == null) return null;
    final assignments = RegExp(
      r'^MINIMUM_CONTEXT_LENGTH[ \t]*=[ \t]*([^\r\n]*)',
      multiLine: true,
    ).allMatches(metadata);
    if (assignments.length != 1) return null;
    final value = assignments.single[1]!.split('#').first.trim();
    if (!RegExp(r'^[1-9](?:_?[0-9]){0,9}$').hasMatch(value)) return null;
    return _positive(int.tryParse(value.replaceAll('_', '')));
  } on FileSystemException {
    return null;
  }
}

String _modelName(dynamic name) =>
    name is String &&
        name.length <= 256 &&
        name.isNotEmpty &&
        name != '*' &&
        !name.contains('://') &&
        !RegExp(r'[\x00-\x1f\x7f?#]').hasMatch(name)
    ? name
    : '';

Map _modelSettings(Map provider, String model) {
  final models = provider['models'];
  if (model.isEmpty) return const {};
  if (models is Map) return mapOf(models[model]);
  if (models is List) {
    final matches = models
        .whereType<Map>()
        .where((entry) => entry['id'] == model)
        .take(2)
        .toList();
    if (matches.length == 1) return matches.single;
  }
  return const {};
}

/// Extract only typed settings from a local agent. Do not copy entire rows,
/// headers, URLs, credentials, command arguments or custom provider names.
Map<String, dynamic> setupBinding(
  ScanFiles files,
  Adapter adapter,
  Map provider,
  AgentInfo info, {
  int? minimum,
}) {
  final id = provider['id'];
  final endpoint = parseEndpoint(provider['endpoint']);
  final host = endpoint?.host, port = endpoint?.port;
  final result = <String, dynamic>{
    'agent': adapter.command,
    'active': false,
    'model': '',
    if (host != null && localHosts.contains(host) && port != null)
      'endpoint': host == '::1' ? '[::1]:$port' : '$host:$port',
  };
  if (id is! String ||
      id.isEmpty ||
      endpoint == null ||
      !localHosts.contains(host)) {
    return result;
  }

  final paths = adapter.table('local_llm')['files'];
  Map config(int index) {
    if (paths is! List || paths.length <= index || paths[index] is! String) {
      return const {};
    }
    final path = paths[index] as String;
    if (path.endsWith('.yaml') || path.endsWith('.yml')) {
      return yamlMap(files.text(path) ?? '');
    }
    return files.json(path);
  }

  String model = '';
  bool active = false;
  dynamic context, reasoning, compression, tools, api, timeout;
  switch (adapter.command) {
    case 'pi' || 'omp' || 'openclaw':
      final primary = config(0);
      final isClaw = adapter.command == 'openclaw';
      final settings = isClaw
          ? mapOf(mapOf(primary['agents'])['defaults'])
          : config(1);
      final providers = mapOf(
        isClaw ? dig(primary, 'models.providers') : primary['providers'],
      );
      final spec = mapOf(providers[id]);
      // DetailReaders can supply an OpenClaw built-in endpoint when
      // agents.defaults.model points to a provider with no explicit entry.
      final implicit =
          isClaw &&
          !providers.containsKey(id) &&
          const {'ollama', 'llama-cpp', 'lmstudio'}.contains(id);
      if (!implicit && spec['baseUrl'] != provider['endpoint']) return result;
      if (adapter.command == 'pi') {
        active = settings['defaultProvider'] == id;
        if (active) model = _modelName(settings['defaultModel']);
        reasoning = settings['defaultThinkingLevel'];
        tools = settings['defaultTools'];
      } else {
        final chosen = isClaw
            ? settings['model']
            : dig(settings, 'modelRoles.default');
        final name = chosen is Map ? chosen['primary'] : chosen;
        active = name is String && name.startsWith('$id/');
        if (active) model = _modelName(name.substring(id.length + 1));
      }
      final entry = _modelSettings(spec, model);
      api = entry['api'] ?? spec['api'];
      context = entry['contextWindow'];
      reasoning ??= entry['reasoning'];
      compression = dig(settings, 'compaction.enabled');
      if (isClaw) {
        timeout = settings['timeoutSeconds'];
        final limit = _positive(settings['contextTokens']);
        final declared = _positive(context);
        if (limit != null && (declared == null || limit < declared)) {
          context = limit;
        }
      }
    case 'opencode':
      final primary = config(0);
      final settings = primary.isEmpty
          ? files.json('~/.config/opencode/opencode.jsonc')
          : primary;
      final spec = mapOf(mapOf(settings['provider'])[id]);
      if (mapOf(spec['options'])['baseURL'] != provider['endpoint']) {
        return result;
      }
      final selected = settings['model'];
      active = selected is String && selected.startsWith('$id/');
      if (active) model = _modelName(selected.substring(id.length + 1));
      final entry = mapOf(mapOf(spec['models'])[model]);
      final limits = mapOf(entry['limit']);
      context = limits['context'];
      // Only a declared compatible adapter can use our chat relay. Unknown
      // limits stay unknown in Diagnostics even when the server has a limit.
      if (spec['npm'] == '@ai-sdk/openai-compatible' &&
          mapOf(spec['models'])[model] is Map &&
          (!limits.containsKey('context') || _positive(context) != null)) {
        api = 'openai-completions';
      }
    case 'dsh':
      final text = files.text(dshProfile) ?? '';
      final (chosen, selected) = dshDefaultModel(text);
      final spec = mapOf(dshProviders(text)[id]);
      if (spec['baseURL'] != provider['endpoint']) return result;
      active = chosen == id;
      if (active) model = _modelName(selected);
      final entry = _modelSettings(spec, model);
      api = entry['api'] ?? spec['api'];
      context = entry['contextWindow'];
    case 'hermes':
      final settings = config(0);
      final selected = mapOf(settings['model']);
      var spec = mapOf(mapOf(settings['providers'])[id]);
      final direct = selected['base_url'] == provider['endpoint'];
      active = selected['provider'] == id || direct && id == 'custom';
      if ((spec['base_url'] ?? spec['api']) != provider['endpoint']) {
        if (!direct) return result;
        spec = const {};
      }
      model = _modelName(
        (active ? selected['default'] : null) ?? spec['default_model'],
      );
      final entry = _modelSettings(spec, model);
      context =
          (active ? selected['context_length'] : null) ??
          entry['context_length'] ??
          spec['context_length'];
      // This guard has exceptions for an explicit LM Studio window and
      // an explicit local num_ctx that satisfies the minimum.
      if (active &&
          minimum != null &&
          !(id.toLowerCase() == 'lmstudio' &&
              _positive(selected['context_length']) != null) &&
          (_positive(selected['ollama_num_ctx']) ?? 0) < minimum) {
        result['agent_min_ctx'] = minimum;
        final window = _positive(context);
        if (window != null && window < minimum) result['below_minimum'] = true;
      }
      api = (active ? selected['api_mode'] : null) ?? spec['api_mode'];
      timeout =
          spec['request_timeout_seconds'] ??
          dig(settings, 'agent.request_timeout_seconds');
      reasoning = dig(settings, 'agent.reasoning_effort');
      compression = dig(settings, 'compression.enabled');
      tools = dig(settings, 'platform_toolsets.cli') ?? settings['toolsets'];
    default:
      final (name, chosen) = splitModel(info.model);
      active =
          provider['active'] == true &&
          (chosen == id || chosen.isEmpty && info.providers.length == 1);
      if (active) model = _modelName(name);
  }
  result.addAll({
    'active': active,
    'model': model,
    'agent_ctx': ?_positive(context),
    'timeout_s': ?_positive(timeout),
    if (compression is bool) 'compression': compression,
    if (tools is List && tools.every((e) => e is String))
      'tools': tools.isNotEmpty,
    if (reasoning is bool) 'reasoning': reasoning ? 'on' : 'off',
    if (const {
      'off',
      'none',
      'minimal',
      'low',
      'medium',
      'high',
      'xhigh',
      'max',
    }.contains(reasoning))
      'reasoning': reasoning,
  });
  // This is a match of configured API styles, not a network reachability
  // claim. Leave custom routes and unsupported wire formats unclassified.
  if (const {
    'openai-completions',
    'chat_completions',
    'openai',
    'openai_chat',
    'chat-completions',
  }.contains(api)) {
    result['api'] = 'openai-completions';
    if (endpoint.path == '/v1' && port != null) result['compatible'] = true;
    if (endpoint.path == '/api') result['compatible'] = false;
  } else if (const {
    'anthropic-messages',
    'openai-responses',
    'responses',
    'ollama',
  }.contains(api)) {
    result['api'] = api;
  }
  return result;
}

/// Provider memory measurements describe a tested candidate, not an applied
/// context. A configured window is split across slots on total-window engines.
void addSetupLimits(
  Map<String, dynamic> path,
  RuntimeRecord rt,
  Map facts,
  Map<String, String> states,
) {
  var name = path['model'] as String;
  if (name.isEmpty) return;
  if (rt.key == 'ollama' &&
      !name.contains(':') &&
      !rt.models.contains(name) &&
      rt.models.contains('$name:latest')) {
    name = '$name:latest';
    path['model'] = name;
  }
  if (!rt.models.contains(name)) {
    if (rt.models.isNotEmpty) path['available'] = false;
    return;
  }
  path['available'] = true;
  if (states.containsKey(name.toLowerCase())) {
    path['loaded'] = states[name.toLowerCase()] == 'loaded';
  }
  if (!rt.running) path['loaded'] = false;
  final math = ConfigMath(facts, name);
  if (math.target.isEmpty) return;
  final current = math.displayCurrent;
  final slots = _positive(math.role(current, 'parallel'));
  final total = _positive(math.role(current, 'context'));
  final perSlot = math.perSlot || math.id('parallel') == null;
  final provider = perSlot
      ? total
      : slots != null && total != null
      ? _positive(total ~/ slots)
      : null;
  final trained = _positive(math.trained);
  final agent = _positive(path['agent_ctx']);
  final gpu = math.role(current, 'gpu_layers');
  final cache = math.role(current, 'cache');
  final level = math.role(current, 'cache_level');
  final levelCache = const {0: 'f16', 1: 'q8_0', 2: 'q4_0'}[level];
  final recorded = math.measurement;
  final measured = _positive(
    recorded['probe'] != null ? math.serverMeasurement['ctx'] : recorded['ctx'],
  );
  path.addAll({
    'provider_ctx': ?provider,
    'trained_ctx': ?trained,
    if (measured != null && (trained == null || measured <= trained))
      'measured_ctx': measured,
    'parallel': ?slots,
    if (gpu is int || gpu == 'all' || gpu == 'auto') 'gpu_layers': gpu,
    for (final key in ['cache_k', 'cache_v'])
      if (const {
        'f16',
        'q8_0',
        'q4_0',
      }.contains(math.role(current, key) ?? cache ?? levelCache))
        key: math.role(current, key) ?? cache ?? levelCache,
  });
  final floor = _positive(path['agent_min_ctx']);
  if (floor != null) {
    final known = [agent, provider, trained].whereType<int>();
    if (known.any((value) => value < floor)) {
      path['below_minimum'] = true;
      return;
    }
    if (known.length == 3) path['below_minimum'] = false;
  }
  if (agent == null ||
      provider == null ||
      trained == null ||
      path['compatible'] == false) {
    return;
  }
  final limits = {'agent': agent, 'provider': provider, 'model': trained};
  final minimum = limits.values.reduce((a, b) => a < b ? a : b);
  path['usable_ctx'] = minimum;
  final lowest = limits.keys.where((key) => limits[key] == minimum).toList();
  if (lowest.length == 1) path['limiting'] = lowest.single;
}

// A single-model llama-server may omit the router's per-model status.
// Require a live inference slot and a single explicit model ID in that case.
Future<String?> standaloneModel(RuntimeRecord rt, int uid) async =>
    (await _standalone(rt, uid))?.name;

Future<({String name, int? context})?> _standalone(
  RuntimeRecord rt,
  int uid,
) async {
  final port = portOf(rt);
  final rows = await httpJson(port, '/models', uid);
  if (rows is! Map || rows['data'] is! List) return null;
  final models = rows['data'] as List;
  if (models.length != 1 || models.single is! Map) return null;
  final entry = models.single as Map;
  final id = entry['id'];
  if (entry.containsKey('status') || id is! String || !rt.models.contains(id)) {
    return null;
  }
  final props = await httpJson(port, '/props', uid);
  return props is Map &&
          props['is_sleeping'] != true &&
          (props['model_alias'] == null || props['model_alias'] == id) &&
          _positive(props['total_slots']) != null &&
          props['default_generation_settings'] is Map
      ? (
          name: id,
          context: _positive(props['default_generation_settings']['n_ctx']),
        )
      : null;
}

const benchmarkSessionAgents = {'pi', 'hermes', 'openclaw', 'omp'};
const benchmarkAgents = {...benchmarkSessionAgents, 'opencode', 'dsh'};

/// An OpenCode profile may leave the limit to the provider. Bound just the
/// disposable profile in that case, without inventing an agent measurement.
int? benchmarkContext(Map path) {
  final declared = _positive(path['agent_ctx']);
  final fallback = path['agent'] == 'opencode' && !path.containsKey('agent_ctx')
      ? _positive(path['provider_ctx'])
      : null;
  final limit = declared ?? fallback;
  if (limit == null) return null;
  return [
    limit,
    _positive(path['provider_ctx']),
    _positive(path['trained_ctx']),
    _positive(path['usable_ctx']),
  ].whereType<int>().reduce((a, b) => a < b ? a : b);
}

const benchmarkProviders = {'llamacpp', 'ollama'};
bool benchmarkPath(Map path, RuntimeRecord rt) =>
    rt.running &&
    benchmarkProviders.contains(rt.key) &&
    benchmarkAgents.contains(path['agent']) &&
    path['active'] == true &&
    path['loaded'] == true &&
    path['available'] == true &&
    path['below_minimum'] != true &&
    path['compatible'] != false &&
    (path['api'] == null || path['api'] == 'openai-completions') &&
    (!const {'omp', 'opencode', 'dsh'}.contains(path['agent']) ||
        path['compatible'] == true && path['api'] == 'openai-completions') &&
    (benchmarkContext(path) ?? 0) >= 2048 &&
    {
      '127.0.0.1:${portOf(rt)}',
      'localhost:${portOf(rt)}',
    }.contains(path['endpoint']) &&
    validBenchmarkModel(path['model']);

bool validBenchmarkModel(Object? name) =>
    name is String &&
    RegExp(r'^[A-Za-z0-9][A-Za-z0-9._+:/-]{0,159}$').hasMatch(name) &&
    !name.contains('..') &&
    !name.contains('//') &&
    !name.toLowerCase().endsWith(':cloud') &&
    !name.toLowerCase().endsWith('-cloud');
