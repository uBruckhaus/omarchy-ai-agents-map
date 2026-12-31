import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'llama_probe.dart';
import 'provider_ops.dart' show httpJson;
import 'posix_ffi.dart';
import 'package:path/path.dart' as p;
import 'context.dart';
import 'desktop.dart' show whichIn;
import 'model_hub.dart' show boundedOutput;

/// llama_tune (task 029): each llama.cpp model measured on this card with
/// the build the llama-server service really runs (ROCm or Vulkan):
/// A split or advanced preset is measured by a private server on Linux.
/// For ordinary models llama-bench tries three batch sizes with the KV cache and flash
/// attention, the fastest prompt processing wins, and the context is what
/// the card's video memory leaves after the measured use. Numbers and
/// names only; nothing is written here (the core turns it into a preview
/// and keeps the record, llm-tuning.json in the app's state folder).

/// llama-bench's batch sizes tried, the batch, the prompt and generation
/// lengths of a run, and the memory kept free for the desktop and growth.
const tuneUbatches = [512, 1024, 2048];
const tuneBatch = 2048, tunePrompt = 2048, tuneGen = 64, tuneMemGen = 16;
const tuneMargin = 512 * 1024 * 1024;

/// What runs the llama-server service: its binary, environment, kind and
/// device lines. [script] marks a wrapper script read while the service was
/// not running: the build it starts and its environment are not known.
final class LlamaBuild {
  LlamaBuild(
    this.binary,
    this.environment,
    this.kind,
    this.version, {
    this.devices = '',
    this.script = false,
  });
  final String binary, kind, version, devices;
  final Map<String, String> environment;
  final bool script;

  /// The build's mark in llm-tuning.json: its kind, the binary's real
  /// folder (a "current" link moved to a new build changes it) and version.
  String get mark {
    var folder = p.dirname(binary);
    try {
      folder = p.dirname(File(binary).resolveSymbolicLinksSync());
    } on FileSystemException {
      // gone: its path as given
    }
    return '$kind $folder $version';
  }
}

/// One run's result: its process output and whether it finished in time.
typedef TuneRun =
    Future<(String, bool)> Function(
      List<String> argv,
      Map<String, String> env,
      Duration timeout,
    );

/// Refuse executable files or directories other accounts can replace.
bool trustedTuneProgram(String path) {
  if (!p.isAbsolute(path) || path != p.normalize(path)) return false;
  final px = Posix();
  for (var item = path; ; item = p.dirname(item)) {
    final st = px.lstatOwn(item);
    if (st == null || (st.uid != 0 && st.uid != px.uid)) return false;
    if (item == path) {
      if ((st.mode & 0xf000) != 0x8000 ||
          (st.mode & 0x12) != 0 ||
          (st.mode & (st.uid == px.uid ? 0x40 : 1)) == 0)
        return false;
    } else if ((st.mode & 0xf000) != 0x4000 ||
        ((st.mode & 0x12) != 0 && (st.mode & 0x200) == 0)) {
      return false;
    }
    if (item == '/') return true;
  }
}

Future<(String, bool)> _run(
  List<String> argv,
  Map<String, String> env,
  Duration timeout,
) async {
  if (!trustedTuneProgram(argv.first)) return ('', false);
  final (out, ok) = await boundedOutput(
    argv,
    maxBytes: 256 * 1024,
    timeout: timeout,
    environment: env,
    // llama-server prints its version to stderr.
    mergeStderr: true,
    stopOnWorkerExit: true,
  );
  return (utf8.decode(out, allowMalformed: true), ok);
}

/// systemd's property line "Environment=A=1 B=two" as a map.
Map<String, String> unitEnvironment(String line) => {
  for (final pair in RegExp(r'(\w+)=("[^"]*"|\S*)').allMatches(line))
    pair.group(1)!: pair.group(2)!.replaceAll('"', ''),
};

/// A KEY=VALUE file (comments and blank lines skipped).
Map<String, String> envFile(String path) {
  try {
    return {
      for (final line in File(path).readAsLinesSync())
        if (RegExp(r'^\s*[A-Za-z_]\w*=').hasMatch(line))
          line.split('=').first.trim(): line
              .substring(line.indexOf('=') + 1)
              .trim()
              .replaceAll(RegExp(r'''^["']|["']$'''), ''),
    };
  } on FileSystemException {
    return const {};
  }
}

final class LlamaTuner {
  LlamaTuner({
    required this.home,
    required this.environment,
    this.sysfs = '/sys/class/drm',
    this.proc = '/proc',
    TuneRun? run,
    this.probe = probeLlamaServer,
    Future<String?> Function(String url)? fetch,
    this.sample = const Duration(milliseconds: 200),
  }) : run = run ?? _run,
       fetch = fetch ?? _fetch;
  final String home, sysfs, proc;
  final Map<String, String> environment;
  final TuneRun run;
  final ServerProbe probe;
  final Future<String?> Function(String url) fetch;
  final Duration sample;

  // The service address is a hint only. Use the same direct, owner-checked
  // loopback requests as setup diagnostics. Never forward a redirect.
  static Future<String?> _fetch(String url) async {
    final uri = Uri.tryParse(url);
    if (uri == null ||
        uri.scheme != 'http' ||
        !const {
          'localhost',
          '127.0.0.1',
          '0.0.0.0',
          '::1',
          '::',
        }.contains(uri.host) ||
        !uri.hasPort ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment ||
        !const {'/models', '/api/ps'}.contains(uri.path))
      return null;
    final value = await httpJson(uri.port, uri.path, Posix().uid);
    return value == null ? null : jsonEncode(value);
  }

  /// The build the llama-server service runs: while it runs, the program
  /// and environment of its main process (a wrapper script that execs the
  /// real binary included); else its ExecStart (links resolved), Environment
  /// and EnvironmentFiles, else llama-server on PATH; null when none is found.
  Future<LlamaBuild?> build() async {
    var binary = '';
    var pid = 0;
    final env = {...environment};
    final (shown, _) = await run(
      [
        '/usr/bin/systemctl',
        '--user',
        'show',
        'llama-server',
        '--property=ExecStart,Environment,EnvironmentFiles,MainPID',
      ],
      environment,
      const Duration(seconds: 10),
    );
    for (final line in const LineSplitter().convert(shown)) {
      if (line.startsWith('ExecStart=')) {
        binary =
            RegExp(
              Platform.isWindows ? r'path=(.+?)\s*;' : r'path=([^ ;]+)',
            ).firstMatch(line)?.group(1) ??
            '';
      } else if (line.startsWith('MainPID=')) {
        pid = int.tryParse(line.substring('MainPID='.length).trim()) ?? 0;
      } else if (line.startsWith('EnvironmentFiles=')) {
        for (final file in RegExp(
          Platform.isWindows
              ? r'([A-Za-z]:[\\/].+?) \(ignore_errors=\w+\)'
              : r'(/\S+) \(ignore_errors=\w+\)',
        ).allMatches(line)) {
          env.addAll(envFile(file.group(1)!));
        }
      } else if (line.startsWith('Environment=')) {
        env.addAll(unitEnvironment(line.substring('Environment='.length)));
      }
    }
    final running = pid > 0 ? _process(pid) : null;
    var script = false;
    if (running != null) {
      binary = running.$1;
      env
        ..clear()
        ..addAll(running.$2);
    } else {
      if (binary.isEmpty) {
        binary = whichIn('llama-server', environment['PATH']) ?? '';
      }
      if (binary.isEmpty) return null;
      try {
        binary = File(binary).resolveSymbolicLinksSync();
      } on FileSystemException {
        return null;
      }
      script = _isScript(binary);
    }
    if (!trustedTuneProgram(binary)) return null;
    final (devices, _) = await run(
      [binary, '--list-devices'],
      env,
      const Duration(seconds: 20),
    );
    final first = RegExp(
      r'^\s+(ROCm|Vulkan|CUDA|Metal|SYCL)\d*:',
      multiLine: true,
    ).firstMatch(devices);
    final (shownVersion, _) = await run(
      [binary, '--version'],
      env,
      const Duration(seconds: 20),
    );
    // "version: 0.8.0-dev (build 12078, …)", older "version: 12078 (…)".
    final version =
        (RegExp(r'build (\d+)').firstMatch(shownVersion) ??
                RegExp(r'version: (\d+)').firstMatch(shownVersion))
            ?.group(1) ??
        '';
    return LlamaBuild(
      binary,
      env,
      first == null ? 'cpu' : first.group(1)!.toLowerCase(),
      version.isEmpty ? '' : 'b$version',
      devices: [
        for (final l in const LineSplitter().convert(devices))
          if (RegExp(r'^\s+(ROCm|Vulkan|CUDA|Metal|SYCL|CPU)\d*:').hasMatch(l))
            l.trim(),
      ].join('\n'),
      script: script,
    );
  }

  /// The running service's program and environment, when its main process
  /// is a llama-server (a wrapper script that execs it counts).
  (String, Map<String, String>)? _process(int pid) {
    try {
      var exe = Link('$proc/$pid/exe').targetSync();
      if (exe.endsWith(' (deleted)')) return null; // replaced since it started
      if (!p.basename(exe).startsWith('llama-server') ||
          !File(exe).existsSync()) {
        return null;
      }
      final environ = File('$proc/$pid/environ').readAsBytesSync();
      final env = <String, String>{};
      for (final entry
          in utf8.decode(environ, allowMalformed: true).split('\x00')) {
        final at = entry.indexOf('=');
        if (at > 0) env[entry.substring(0, at)] = entry.substring(at + 1);
      }
      return (exe, env);
    } on FileSystemException {
      return null;
    }
  }

  static bool _isScript(String path) {
    try {
      final file = File(path).openSync();
      try {
        final head = file.readSync(2);
        return head.length == 2 && head[0] == 0x23 && head[1] == 0x21; // #!
      } finally {
        file.closeSync();
      }
    } on FileSystemException {
      return false;
    }
  }

  /// The card with the most video memory: (total, used) in bytes, or null.
  (int, int)? vram() {
    (int, int)? best;
    try {
      for (final e in Directory(sysfs).listSync()) {
        final name = p.basename(e.path);
        if (!RegExp(r'^card\d+$').hasMatch(name)) continue;
        int? read(String what) => int.tryParse(
          File(
            '${e.path}/device/mem_info_vram_$what',
          ).readAsStringSync().trim(),
        );
        final total = read('total'), used = read('used');
        if (total == null || used == null) continue;
        if (best == null || total > best.$1) best = (total, used);
      }
    } on FileSystemException {
      return best;
    }
    return best;
  }

  /// What holds the card now (the refusal's text), or '' when it is free: a
  /// model loaded in the llama.cpp router or in Ollama.
  Future<String> busy(String address) async {
    final router = await fetch('http://$address/models');
    if (router != null && RegExp(r'"value"\s*:\s*"loaded"').hasMatch(router)) {
      return 'The card is in use: a model is loaded in llama.cpp. Measure again when it is idle.';
    }
    final ollama = await fetch('http://127.0.0.1:11434/api/ps');
    if (ollama != null) {
      Object? models;
      try {
        final data = jsonDecode(ollama);
        models = data is Map ? data['models'] : null;
      } on FormatException {
        models = null; // not Ollama on that port
      }
      if (models is List && models.isNotEmpty) {
        return 'The card is in use: a model is loaded in Ollama. Measure again when it is idle.';
      }
    }
    return '';
  }

  /// Measures [names] (models of [folder]); [ini] is models.ini's text now.
  Future<Map<String, dynamic>> measure(
    List<String> names,
    String folder,
    String address,
    String ini,
    String? Function(String folder, String name) modelFile, {
    String? goal,
  }) async {
    final built = await build();
    if (built == null) {
      throw const FormatException('llama.cpp is not installed');
    }
    if (built.script) {
      throw const FormatException(
        'llama.cpp is started by a script: start its service, then measure again',
      );
    }
    final bench = p.join(p.dirname(built.binary), 'llama-bench');
    final holder = await busy(address);
    if (holder.isNotEmpty) throw FormatException(holder);
    final measured = <Map<String, dynamic>>[];
    final skipped = <Map<String, dynamic>>[];
    for (final name in names) {
      try {
        final result = await _one(
          built,
          bench,
          address,
          name,
          folder,
          ini,
          modelFile,
          goal,
        );
        result.containsKey('reason')
            ? skipped.add(result)
            : measured.add(result);
      } on Object catch (error) {
        skipped.add({'name': name, 'reason': '$error'.split('\n').first});
      }
    }
    return {
      'build': built.kind,
      'build_path': built.binary,
      'version': built.version,
      'mark': built.mark,
      'models': measured,
      'skipped': skipped,
    };
  }

  Future<Map<String, dynamic>> _one(
    LlamaBuild built,
    String bench,
    String address,
    String name,
    String folder,
    String ini,
    String? Function(String folder, String name) modelFile,
    String? goal,
  ) async {
    final file = modelFile(folder, name);
    if (file == null) return {'name': name, 'reason': 'no model file'};
    final have = ContextReader.llamaEffective(ini, name);
    final advanced = Platform.isLinux && needsServerProbe(file, have);
    final settings = probeSettings(have);
    final cacheK = settings.cacheK;
    final cacheV = !advanced && (have['cache-type-v'] ?? '').isEmpty
        ? cacheK
        : settings.cacheV;
    final flash = settings.flash;
    final meta = readGguf(file);
    final arch = meta['general.architecture'] ?? '';
    final trained = meta['$arch.context_length'];
    final (perToken, fixed) = kvLayout(meta, cacheK, cacheV: cacheV);
    if (perToken <= 0) {
      return {'name': name, 'reason': 'its memory per token is not known'};
    }
    final card = vram();
    if (card == null) return {'name': name, 'reason': 'no graphics card found'};
    (int, int)? baseline() {
      final now = vram();
      if (now == null ||
          now.$1 != card.$1 ||
          now.$2 > card.$2 + tuneMargin ||
          now.$1 - now.$2 <= tuneMargin) {
        return null;
      }
      return now;
    }

    if (advanced) {
      final List<String> options;
      final String signature;
      try {
        options = probeOptions(have);
        signature = probeKey(file, have, built.devices);
      } on FormatException {
        return {
          'name': name,
          'reason': 'Check the local model files and inference settings',
        };
      }
      final batch = settings.batch;
      var physical = settings.physical;
      var testedSignature = signature;
      final args = [
        '--model',
        file,
        ...options,
        '--flash-attn',
        flash,
        '--cache-type-k',
        cacheK,
        '--cache-type-v',
        cacheV,
        '--batch-size',
        '$batch',
        '--ubatch-size',
      ];
      final limit = trained is int && trained > 0 ? trained : 0;
      final current = int.tryParse(have['ctx-size'] ?? '') ?? 0;
      if (limit < minContext ||
          (goal == null && !const {null, '', '1'}.contains(have['parallel']))) {
        return {
          'name': name,
          'reason': 'Could not verify the model with llama-server',
        };
      }
      var window = current.clamp(minContext, limit);
      Map<String, dynamic>? best;
      // Grow a verified preset, or back off a failed start. Never regrow
      // into a failed window, or replace a working result after a miss.
      var retries = 0;
      for (var attempt = 0; attempt < 3; attempt++) {
        final before = baseline();
        if (before == null) break;
        var peak = before.$2;
        final pressure = Completer<void>();
        final timer = Timer.periodic(sample, (_) {
          final now = vram();
          if (now != null) peak = math.max(peak, now.$2);
          if (card.$1 - peak < tuneMargin && !pressure.isCompleted) {
            pressure.complete();
          }
        });
        ProbeRate? rate;
        try {
          rate = await probe(
            built.binary,
            built.environment,
            [...args, '$physical'],
            window,
            pressure: pressure.future,
          );
        } finally {
          timer.cancel();
        }
        final used = peak - before.$2;
        final free = card.$1 - peak - tuneMargin;
        if (rate == null || free < 0) {
          if (best != null || attempt == 2) break;
          final smaller = smallerTrialContext(window, ++retries);
          // Advanced accepts physical batches from 64. Never raise an
          // existing smaller value to reach that floor.
          final nextBatch = math.min(physical, math.max(64, physical ~/ 2));
          if (smaller == window && nextBatch == physical) break;
          if (await busy(address) != '') break;
          if (probeKey(file, have, built.devices) != signature) break;
          testedSignature = probeKey(file, {
            ...have,
            'ubatch-size': '$nextBatch',
          }, built.devices);
          window = smaller;
          physical = nextBatch;
          continue;
        }
        if (used <= 0) break;
        best = {
          'name': name,
          'goal': ?goal,
          'ctx': window,
          'ubatch': physical,
          'batch': batch,
          'pp': rate.pp,
          'tg': rate.tg,
          'used': used,
          'reserve': tuneMargin,
          'cache_k': cacheK,
          'cache_v': cacheV,
          'cache': cacheK,
          'flash': flash,
          'probe': testedSignature,
          if (retries > 0) 'sourceProbe': signature,
          'vram': card.$1,
        };
        if (retries > 0) break;
        final next = math.min(
          limit,
          (window + free ~/ perToken) ~/ step * step,
        );
        if (next <= window) break;
        window = next;
      }
      return best ??
          {
            'name': name,
            'reason': 'Could not verify the model with llama-server',
          };
    }
    if (!trustedTuneProgram(bench)) {
      return {
        'name': name,
        'reason': 'llama-bench is not next to the llama.cpp the service runs',
      };
    }
    List<String> argv(List<int> ubatches, int gen, int repeats) => [
      bench,
      '-m',
      file,
      '-ngl',
      '99',
      '-fa',
      flash == 'off' ? '0' : '1',
      '-ctk',
      cacheK,
      '-ctv',
      cacheV,
      '-b',
      '$tuneBatch',
      '-ub',
      ubatches.join(','),
      '-p',
      '$tunePrompt',
      '-n',
      '$gen',
      '-r',
      '$repeats',
      '-o',
      'json',
    ];
    // Speed: the fastest prompt processing; within 3 % the smaller batch,
    // which needs less memory. Generation barely depends on it.
    var candidates = tuneUbatches;
    Future<(String, bool)> speeds() => run(
      argv(candidates, tuneGen, 2),
      built.environment,
      const Duration(minutes: 10),
    );
    var (speedText, done) = await speeds();
    // A large batch can abort the entire combined run, losing the JSON.
    if (!done && await busy(address) == '' && baseline() != null) {
      candidates = [tuneUbatches.first];
      (speedText, done) = await speeds();
    }
    if (!done) return {'name': name, 'reason': 'llama-bench did not finish'};
    final rows = _rows(speedText);
    double rate(int ub, {required bool prompt}) =>
        rows
            .where(
              (r) =>
                  r['n_ubatch'] == ub &&
                  (prompt ? r['n_prompt'] != 0 : r['n_gen'] != 0),
            )
            .map((r) => (r['avg_ts'] as num).toDouble())
            .firstOrNull ??
        0;
    // Prefer generation speed for quick replies. For sustained work,
    // accept a smaller batch within 10 percent of peak prompt throughput.
    double score(int ub) => rate(ub, prompt: goal != 'fast');
    final tolerance = goal == 'sustained' ? 1.10 : 1.03;
    var winner = 0;
    for (final ub in candidates) {
      if (score(ub) <= 0 || !score(ub).isFinite) continue;
      if (winner == 0 || score(ub) > score(winner) * tolerance) {
        winner = ub;
      }
    }
    if (winner == 0) return {'name': name, 'reason': 'llama-bench failed'};
    // Only fall back to smaller batches with a measured speed.
    var reason = 'it does not fit on the card';
    for (final trial in candidates.reversed) {
      if (trial > winner || score(trial) <= 0 || !score(trial).isFinite) {
        continue;
      }
      if (trial != winner && await busy(address) != '') break;
      final before = baseline()?.$2;
      if (before == null) break;
      var peak = before;
      final timer = Timer.periodic(sample, (_) {
        final now = vram();
        if (now != null && now.$2 > peak) peak = now.$2;
      });
      bool memDone;
      try {
        (_, memDone) = await run(
          argv([trial], tuneMemGen, 1),
          built.environment,
          const Duration(minutes: 5),
        );
      } finally {
        timer.cancel();
      }
      if (!memDone) {
        reason = 'llama-bench did not finish';
        continue;
      }
      final now = vram();
      if (now != null && now.$2 > peak) peak = now.$2;
      final used = peak - before;
      // The run held a KV cache for its own tokens; the context gets the rest.
      final tokens = tunePrompt + tuneMemGen;
      final room = card.$1 - before - tuneMargin - used;
      var ctx = room > 0 ? room ~/ perToken + tokens : 0;
      ctx = ctx ~/ step * step;
      if (trained is int && trained > 0 && ctx > trained) ctx = trained;
      if (used <= 0) break;
      if (ctx < minContext) continue;
      return {
        'name': name,
        'goal': ?goal,
        'ctx': ctx,
        'ubatch': trial,
        'batch': tuneBatch,
        'pp': rate(trial, prompt: true).round(),
        'tg': rate(trial, prompt: false).round(),
        'used': used,
        'reserve':
            (used - sizeOf(file) - fixed - tokens * perToken).clamp(0, used) +
            tuneMargin,
        'cache_k': cacheK,
        'cache_v': cacheV,
        'cache': cacheK,
        'flash': flash,
      };
    }
    return {'name': name, 'reason': reason};
  }

  static List<Map> _rows(String text) {
    final start = text.indexOf('[');
    if (start < 0) return const [];
    try {
      final data = jsonDecode(text.substring(start));
      return data is List
          ? [
              for (final r in data)
                if (r is Map) r,
            ]
          : const [];
    } on FormatException {
      return const [];
    }
  }
}

/// A transient memory shortage must never silently shorten a saved window.
bool wouldShrinkContext(String ini, Map model) {
  final have = ContextReader.llamaEffective(ini, model['name'] as String);
  final current = int.tryParse(have['ctx-size'] ?? '');
  return current != null && (current == 0 || current > (model['ctx'] as int));
}

/// models.ini with a measured model's section: ctx-size, the batch sizes,
/// and the KV cache and flash attention where nothing is set.
String tunedIniText(String old, Map<String, dynamic> m) {
  final name = m['name'] as String;
  var text = ContextReader.llamaSizedText(old, name, m['ctx'] as int);
  if (m['goal'] != null) {
    text = ContextReader.iniText(text, name, 'parallel', '1');
  }
  text = ContextReader.iniText(text, name, 'ubatch-size', '${m['ubatch']}');
  return ContextReader.iniText(text, name, 'batch-size', '${m['batch']}');
}

/// llm-tuning.json in the app's state folder: each model's last
/// measurement, `{"models": {name: {mark, build_path, version, kind, ctx,
/// ubatch, pp, tg, date} or {mark, reason, date}}}`. Undo of the models.ini
/// change keeps it: a model is measured once per build, also when skipped.
Map<String, dynamic> readTuningRecord(String path) {
  try {
    final data = jsonDecode(File(path).readAsStringSync());
    if (data is Map && data['models'] is Map) {
      return Map<String, dynamic>.from(data);
    }
  } on Object {
    // none, or unreadable: nothing measured yet
  }
  return {'models': <String, dynamic>{}};
}

/// [record] with [measured]'s models and skipped models added.
Map<String, dynamic> withMeasurement(
  Map<String, dynamic> record,
  Map<String, dynamic> measured,
  DateTime now,
) {
  final models = Map<String, dynamic>.from(record['models'] as Map? ?? {});
  final common = {
    'mark': measured['mark'],
    'build_path': measured['build_path'],
    'version': measured['version'],
    'kind': measured['build'],
    'date': now.toUtc().toIso8601String(),
  };
  for (final m in (measured['models'] as List? ?? const []).cast<Map>()) {
    models['${m['name']}'] = {
      ...common,
      if (m['probe'] != null) ...{
        'probe': m['probe'],
        'sourceProbe': ?m['sourceProbe'],
        'vram': m['vram'],
        'batch': m['batch'],
        'flash': m['flash'],
      },
      for (final k in const [
        'ctx',
        'ubatch',
        'pp',
        'tg',
        'used',
        'reserve',
        'cache_k',
        'cache_v',
      ])
        k: m[k],
    };
  }
  for (final m in (measured['skipped'] as List? ?? const []).cast<Map>()) {
    models['${m['name']}'] = {...common, 'reason': m['reason']};
  }
  return {'models': models};
}

/// Drop stale server measurements before diagnostics, automatic tuning and
/// configuration read them. Standard benchmark records remain compatible.
Map<String, dynamic> matchingTuningRecord(
  Map<String, dynamic> record,
  LlamaBuild built,
  ContextReader reader,
  String folder,
  List<String> names,
  int vram,
) {
  final rows = Map<String, dynamic>.from(record['models'] as Map? ?? {});
  String? ini;
  for (final name in names) {
    final row = rows[name];
    if (row is! Map || row['mark'] != built.mark) continue;
    try {
      final file = reader.llamaModelFile(folder, name);
      if (file == null) {
        if (row['probe'] != null) rows.remove(name);
        continue;
      }
      ini ??= File(reader.modelsIni).existsSync()
          ? File(reader.modelsIni).readAsStringSync()
          : '';
      final have = ContextReader.llamaEffective(ini, name);
      if (row['probe'] != null) {
        // A retry can change the physical batch. Recognize both the
        // original preset and the exact tested settings after approval.
        final current = probeKey(file, have, built.devices);
        if (row['vram'] != vram ||
            (row['probe'] != current && row['sourceProbe'] != current)) {
          rows.remove(name);
        }
      } else if (Platform.isLinux &&
          needsServerProbe(file, have) &&
          (row['reason'] == null ||
              '${row['reason']}'.startsWith('llama-bench'))) {
        rows.remove(name);
      }
    } on Object {
      rows.remove(name);
    }
  }
  return {'models': rows};
}

/// The models of [names] with no record for the build [mark].
List<String> untunedModels(
  Map<String, dynamic> record,
  List<String> names,
  String mark,
) {
  final models = record['models'] as Map? ?? const {};
  return [
    for (final n in names)
      if ((models[n] as Map?)?['mark'] != mark) n,
  ];
}
