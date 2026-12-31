import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;
import 'pc_facts.dart';
import 'private_probe.dart';
import 'scan_files.dart';
import 'strata.dart';
import 'tuning_temperature.dart';

const strataWindows = {32768, 65536, 131072};
const _home = '/home/test/.local/share/strata';
const _gib = 1 << 30;

Never _invalid() => throw const FormatException('unsupported');

/// Accept only the local component-based, single GPU Coder layout. Never
/// forward a service command, environment, log path, vision helper or preset.
final class StrataProbe {
  StrataProbe._(
    this.mounts,
    this.config,
    this.revision,
    this.context,
    this.resident,
    this.kv,
    this.weightBytes,
  );

  final List<String> mounts;
  final Map<String, dynamic> config;
  final String revision, kv;
  final int context, resident, weightBytes;
  List<int> get targets => [
    for (final size in strataWindows)
      if (size != context && size >= resident) size,
  ];

  static StrataProbe? find(ScanFiles files, String model) {
    if (!Platform.isLinux || !StrataFacts.modelId.hasMatch(model)) return null;
    try {
      return StrataProbe._read(files, model);
    } on IOException {
      return null;
    } on FormatException {
      return null;
    } on ArgumentError {
      return null;
    }
  }

  factory StrataProbe._read(ScanFiles files, String model) {
    final strata = StrataFacts(files);
    final terminal = p.join(strata.dataDir, 'terminal');
    final components = p.join(strata.dataDir, 'components');
    final path = p.join(strata.installDir, 'strata-$model.json');
    final bytes = files.bytes(path, limit: StrataFacts.maxJson);
    if (bytes == null) _invalid();
    final source = jsonDecode(utf8.decode(bytes));
    if (source is! Map ||
        source['backend'] != 'hip' ||
        source['exe'] != 'component:strata-engine' ||
        source['gpu'] != 0 ||
        source['lib_dirs'] is! List ||
        (source['lib_dirs'] as List).isNotEmpty ||
        source['args'] is! List ||
        source['model_name'] is! String ||
        !StrataFacts.modelId.hasMatch(source['model_name'] as String)) {
      _invalid();
    }

    final identity = <Object>[model, sha256.convert(bytes).toString()];
    final mounts = <String>[];
    void remember(String path, {bool dir = false}) {
      final signature = files.posix.signature(path);
      if (signature == null ||
          !p.isAbsolute(path) ||
          files.credential(path) ||
          File(path).resolveSymbolicLinksSync() != path ||
          FileSystemEntity.typeSync(path, followLinks: false) !=
              (dir
                  ? FileSystemEntityType.directory
                  : FileSystemEntityType.file)) {
        _invalid();
      }
      identity.add([path, signature]);
    }

    remember(path);
    remember(terminal, dir: true);
    remember(components, dir: true);
    final release = Directory('$terminal/current').resolveSymbolicLinksSync();
    if (p.dirname(release) != terminal ||
        source['cwd'] != release ||
        !RegExp(r'^[0-9][0-9A-Za-z._-]*$').hasMatch(p.basename(release))) {
      _invalid();
    }
    remember('$release/bin/strata');
    final engines = '$components/engine';
    remember(engines, dir: true);
    var hasEngine = false;
    for (final engine in files.list(engines, limit: 32)..sort()) {
      if (Directory(engine).existsSync()) {
        remember(engine, dir: true);
        if (File('$engine/engine-component.json').existsSync()) {
          remember('$engine/engine-component.json');
          if (File('$engine/strata').existsSync()) {
            remember('$engine/strata');
            hasEngine = true;
          }
        }
      }
    }
    if (!hasEngine) _invalid();
    final version = p.basename(release);
    mounts.addAll([
      '--ro-bind',
      release,
      '$_home/terminal/$version',
      '--symlink',
      version,
      '$_home/terminal/current',
      '--ro-bind',
      engines,
      '$_home/components/engine',
    ]);

    final parsed = <String, String>{};
    final args = source['args'] as List;
    for (var i = 0; i < args.length; i++) {
      final key = args[i];
      if (key == '--vision') continue;
      if (key is! String ||
          !const {
            '--pack',
            '--native',
            '--ple-gguf',
            '--expert-profile',
            '--expert-cache',
            '--prefill',
            '--spec',
            '--spec-min-p',
            '--mtp',
            '--max-context',
            '--kv',
            '--kv-resident',
            '--vram-reserve-mib',
          }.contains(key) ||
          parsed.containsKey(key) ||
          ++i >= args.length ||
          args[i] is! String) {
        _invalid();
      }
      parsed[key] = args[i] as String;
    }
    String field(String key) => parsed[key] ?? _invalid();
    int number(String key) => int.tryParse(field(key)) ?? _invalid();
    final saved = number('--max-context'),
        resident = number('--kv-resident'),
        reserve = number('--vram-reserve-mib'),
        kv = field('--kv');
    if (!strataWindows.contains(saved) ||
        resident <= 0 ||
        resident > saved ||
        reserve < 0 ||
        reserve > 65536 ||
        !const {'int8', 'q4_0'}.contains(kv) ||
        field('--expert-cache') != 'auto' ||
        field('--prefill') != 'auto' ||
        number('--spec') < 0 ||
        number('--spec') > 8 ||
        !RegExp(r'^0\.[0-9]{1,6}$').hasMatch(field('--spec-min-p'))) {
      _invalid();
    }

    final pack = field('--pack'),
        native = field('--native'),
        ple = field('--ple-gguf'),
        expert = field('--expert-profile'),
        mtp = field('--mtp');
    final base = p.dirname(p.dirname(pack));
    if (pack != p.join(base, 'packs', model) ||
        mtp != p.join(base, 'mtp', 'rt') ||
        source['tokenizer'] != '$pack/tokenizer' ||
        !p.isWithin(p.join(base, 'models'), native) ||
        p.dirname(native) != p.dirname(ple) ||
        !native.endsWith('-00001-of-00002.gguf') ||
        ple !=
            native.replaceFirst(
              '-00001-of-00002.gguf',
              '-00002-of-00002.gguf',
            ) ||
        expert != '$release/data/expert-profile-coder.bin') {
      _invalid();
    }
    remember(expert);
    remember(pack, dir: true);
    remember('$pack/tokenizer', dir: true);
    remember('$pack/dense.bin');
    remember(mtp, dir: true);
    for (final folder in [pack, '$pack/tokenizer', mtp]) {
      final entries = files.list(folder, limit: 129)..sort();
      if (entries.length > 128) _invalid();
      for (final entry in entries) {
        if (entry != '$pack/tokenizer') remember(entry);
      }
    }
    remember(native);
    remember(ple);
    final weights = File(native).lengthSync() + File(ple).lengthSync();
    if (weights <= 0) _invalid();
    final mapped = <String, String>{
      pack: '/inputs/pack',
      mtp: '/inputs/mtp',
      native: p.join('/inputs', p.basename(native)),
      ple: p.join('/inputs', p.basename(ple)),
    };
    for (final entry in mapped.entries) {
      mounts.addAll(['--ro-bind', entry.key, entry.value]);
    }
    parsed['--expert-profile'] =
        '$_home/terminal/$version/data/expert-profile-coder.bin';
    parsed['--vram-reserve-mib'] = math.max(3072, reserve).toString();
    final config = <String, dynamic>{
      'backend': 'hip',
      'exe': 'component:strata-engine',
      'model_name': source['model_name'],
      'gpu': 0,
      'gpus_asked': true,
      'lib_dirs': <String>[],
      'tokenizer': '/inputs/pack/tokenizer',
      'cwd': '$_home/terminal/$version',
      'log': '/tmp/engine.log',
      'port': 11434,
      'args': [
        for (final entry in parsed.entries) ...[
          entry.key,
          mapped[entry.value] ?? entry.value,
        ],
      ],
    };
    return StrataProbe._(
      mounts,
      config,
      sha256.convert(utf8.encode(jsonEncode(identity))).toString(),
      saved,
      resident,
      kv,
      weights,
    );
  }

  Map<String, dynamic> settings(int window) {
    if (window != context && !targets.contains(window)) _invalid();
    final args = List<String>.from(config['args'] as List);
    args[args.indexOf('--max-context') + 1] = window.toString();
    return {...config, 'args': args, 'args_written': args};
  }
}

/// The two local shards are memory mapped. Require a conservative combined
/// budget before loading and monitor available RAM/VRAM throughout inference.
String? strataGuard(
  Map readings,
  int availableRam,
  int weights, {
  required bool starting,
}) {
  for (final key in [
    'cpu_c',
    'gpu_c',
    'hotspot_c',
    'vram_c',
    'vram_total',
    'vram_used',
    'gpu_busy_percent',
  ]) {
    final n = readings[key];
    if (n is! num || !n.isFinite || n < 0 || key.endsWith('_c') && n == 0) {
      return 'sensors';
    }
  }
  if (readings['cpu_c'] >= (starting ? 75 : 80) ||
      [
        'gpu_c',
        'hotspot_c',
        'vram_c',
      ].any((k) => readings[k] >= (starting ? 82 : 88))) {
    return 'thermal';
  }
  final free = readings['vram_total'] - readings['vram_used'];
  if (free < _gib ~/ 2 || availableRam < 5 * _gib) return 'capacity';
  if (starting &&
      (readings['gpu_busy_percent'] >= 30 ||
          free < 21 * _gib ||
          weights <= 0 ||
          availableRam < weights * 4 ~/ 5 + 3 * _gib ||
          free + availableRam < weights + 10 * _gib)) {
    return 'capacity';
  }
  return null;
}

Future<Map<String, dynamic>> compareStrata(
  ScanFiles files,
  String model,
  int target,
  String revision,
  void Function(double) progress,
) async {
  final probe = StrataProbe.find(files, model);
  if (probe == null || probe.revision != revision) {
    return {'refused': 'changed'};
  }
  if (!probe.targets.contains(target)) return {'refused': 'unsupported'};
  final random = math.Random.secure();
  final codes = <String>{};
  while (codes.length < 3) {
    codes.add((10000 + random.nextInt(90000)).toString());
  }
  bool changed() => StrataProbe.find(files, model)?.revision != revision;
  String? guard({bool starting = false}) {
    final sample = readTuningSensors();
    if (sample.hot) return 'thermal';
    return strataGuard(
      sample.readings,
      PcFacts.memory(
            File('/proc/meminfo').readAsStringSync(),
          )['MemAvailable'] ??
          0,
      probe.weightBytes,
      starting: starting,
    );
  }

  final rows = <String, dynamic>{};
  for (final entry in {'current': probe.context, 'draft': target}.entries) {
    if (rows.isNotEmpty) await Future<void>.delayed(const Duration(seconds: 4));
    if (changed()) return {'refused': 'changed'};
    if (guard(starting: true) case final String reason) {
      return {'refused': reason};
    }
    final result = await privateProbe(
      mounts: probe.mounts,
      guard: guard,
      input: {
        'strata': probe.settings(entry.value),
        'context': entry.value,
        'resident': probe.resident,
        'kv': probe.kv,
        'codes': codes.toList(),
      },
      progress: (v) => progress((rows.length + v) / 2),
    );
    if (changed()) return {'refused': 'changed'};
    if (result.containsKey('refused')) return result;
    final count = result['tested_tokens'];
    if (count is! int ||
        count <= 0 ||
        count > 2048 ||
        rows.isNotEmpty && rows['current']['tested_tokens'] != count) {
      return {'refused': 'probe'};
    }
    rows[entry.key] = result;
  }
  return rows;
}
