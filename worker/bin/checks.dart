// Omarchy AI Agents Map. One reviewed local operation per process.
import 'dart:convert';
import 'dart:io';

import 'package:maprisma_core/src/agent_benchmark.dart';
import 'package:maprisma_core/src/comparison_evidence.dart';
import 'package:maprisma_core/src/connect_apply.dart';
import 'package:maprisma_core/src/context.dart';
import 'package:maprisma_core/src/desktop.dart';
import 'package:maprisma_core/src/identity.dart';
import 'package:maprisma_core/src/llama_tune.dart';
import 'package:maprisma_core/src/local_agent_session.dart';
import 'package:maprisma_core/src/posix_ffi.dart';
import 'package:maprisma_core/src/private_probe.dart';
import 'package:maprisma_core/src/provider_measure.dart';
import 'package:maprisma_core/src/provider_scans.dart';
import 'package:maprisma_core/src/read_service.dart';
import 'package:maprisma_core/src/scenario_history.dart';
import 'package:maprisma_core/src/service_i18n.dart';
import 'package:maprisma_core/src/settings.dart';
import 'package:maprisma_core/src/setup_diagnostics.dart';

Future<Map> check(String method, Map<String, dynamic> p) async {
  final id = AppIdentity();
  final settings = SettingsStore(id);
  final reads = ReadService(
    id,
    settings,
    detectDesktop(id, Posix()),
    ServiceI18n(id, settings),
  );
  final scans = ProviderScans(reads.files);
  final history = ScenarioHistory(settings);
  switch (method) {
    case 'models.setup':
      return diagnoseSetup(reads, p);
    case 'agents.ollama_models':
      final agent = reads.catalog
          .scan()
          .where((a) => a.command == p['command'])
          .firstOrNull;
      if (p.length != 1 ||
          agent == null ||
          !ollamaSessionAgent(agent) ||
          reads.catalog.resolveProgram(agent.adapter) == null) {
        throw const FormatException();
      }
      final result = localOllamaModels(scans);
      return {'running': result.running, 'models': result.models};
    case 'models.scenario_delete':
      return {'deleted': history.deleteRuns(p)};
    case 'models.scenarios':
      if (!validScenario(p)) throw const FormatException();
      return history.lookup(
        p,
        scenarioStamp(await comparisonEvidence(reads, p)),
      );
    case 'models.benchmark':
      if (!validBenchmarkRequest(p)) throw const FormatException();
      final target = Map.of(p)..remove('goal');
      Future<String?> stamp() async =>
          scenarioStamp(await comparisonEvidence(reads, target));
      final before = await stamp();
      if (before == null && p['goal'] == 'session')
        return {'refused': 'unavailable'};
      final relay = Directory('/tmp').createTempSync('maprisma-check-');
      try {
        final result = await benchmarkAgent(reads, p, relay.path, (_) {});
        if (result.containsKey('refused')) return result;
        if (before != null && await stamp() != before)
          return {'refused': 'unavailable'};
        return history.finish(p, {
          ...result,
          if (before != null) '_scenarioStamp': before,
        });
      } finally {
        if (relay.existsSync()) relay.deleteSync(recursive: true);
      }
    case 'models.measure':
    case 'models.tune':
      final rt = scans
          .scan()
          .where((r) => r.key == p['key'] && r.installed)
          .firstOrNull;
      if (rt == null) throw const FormatException();
      if (method == 'models.measure' && validMeasureRequest(p, rt)) {
        return measureProvider(
          reads.files,
          scans,
          rt,
          p['model'] as String,
          p['profile'] as String,
        );
      }
      final models = p['models'];
      if (method != 'models.tune' ||
          rt.key != 'llamacpp' ||
          p.length != 3 ||
          p['goal'] != 'balanced' ||
          models is! List ||
          models.length != 1 ||
          models.single is! String ||
          !rt.models.contains(models.single)) {
        throw const FormatException();
      }
      final reader = ContextReader(reads.files, ConfigFiles(Posix(), id.home));
      final ini = reads.files.text(reader.modelsIni) ?? '';
      try {
        return await LlamaTuner(
          home: id.home,
          environment: id.environment,
        ).measure(
          [models.single as String],
          reads.files.expand(rt.modelsDir),
          rt.address,
          ini,
          reader.llamaModelFile,
          goal: 'balanced',
        );
      } on FormatException catch (e) {
        return {'refused': e.message};
      }
    default:
      throw const FormatException();
  }
}

Future<void> main(List<String> args) async {
  if (args.length == 1 && args.single == '--private-probe') {
    exit(await privateProbeMain());
  }
  if (args.isNotEmpty || !Platform.isLinux) exit(64);
  try {
    final bytes = <int>[];
    await for (final chunk in stdin) {
      if (bytes.length + chunk.length > 16385) throw const FormatException();
      bytes.addAll(chunk);
      if (bytes.contains(10)) break;
    }
    final msg = jsonDecode(utf8.decode(bytes)) as Map;
    if (msg['protocol'] != 2 || msg['id'] != 1) throw const FormatException();
    final result = await check(
      msg['method'] as String,
      msg['params'] as Map<String, dynamic>,
    );
    stdout.writeln(jsonEncode({'id': 1, 'result': result}));
    await stdout.flush();
    exit(0);
  } on Object {
    stderr.writeln('Invalid request or setup unavailable.');
    exit(1);
  }
}
