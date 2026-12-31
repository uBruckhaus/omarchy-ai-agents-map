import 'dart:convert';
import 'dart:io';
import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;
import 'desktop.dart';
import 'private_probe.dart';
import 'scan_files.dart';

final _part = RegExp(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]*$');
bool ollamaProbeName(String name) {
  final fields = name.split(':');
  if (fields.length != 2 || fields.first.split('/').length > 2) return false;
  return [
    ...fields.first.split('/'),
    fields.last,
  ].every((part) => _part.hasMatch(part) && !part.contains('..'));
}

Never _unsupported() => throw const FormatException('unsupported');

/// Expose only this manifest and its declared local layers. The store itself
/// stays outside the mount namespace, including its metadata and other tags.
final class OllamaProbe {
  OllamaProbe._(this.digest, this.mounts, this.identity);
  final String digest;
  final List<String> mounts;
  final List<Object> identity;

  factory OllamaProbe(ScanFiles files, String folder, String model) =>
      _inspect(files, folder, model, session: false);

  /// A session uses the existing server. Check its local model and config,
  /// without requiring a second executable in the sandbox's binary layout.
  static bool localSessionModel(ScanFiles files, String folder, String model) {
    try {
      _inspect(files, folder, model, session: true);
      return true;
    } on FileSystemException {
      return false;
    } on FormatException {
      return false;
    }
  }

  static OllamaProbe _inspect(
    ScanFiles files,
    String folder,
    String model, {
    required bool session,
  }) {
    if (!ollamaProbeName(model) || !p.isAbsolute(folder)) _unsupported();
    final root = Directory(folder).resolveSymbolicLinksSync();
    final name = model.split(':');
    final parts = name.first.split('/');
    if (parts.length == 1) parts.insert(0, 'library');
    final tail = p.joinAll([...parts, name.last]);
    final legacy = 'manifests/registry.ollama.ai/$tail';
    final modern = 'manifests-v2/ollama.com/$tail';
    final old = File('$root/$legacy').existsSync();
    if (old && File('$root/$modern').existsSync()) _unsupported();
    final manifest = old ? legacy : modern;
    final path = '$root/$manifest';
    final resolved = File(path).resolveSymbolicLinksSync();
    final blobRoot = '$root/blobs';
    if (files.credential(resolved) ||
        resolved != path &&
            (p.dirname(resolved) != blobRoot ||
                !RegExp(
                  r'^sha256-[a-f0-9]{64}$',
                ).hasMatch(p.basename(resolved)))) {
      _unsupported();
    }
    final bytes = files.bytes(resolved, limit: 1000000);
    if (bytes == null) _unsupported();
    final digest = sha256.convert(bytes).toString();
    final doc = jsonDecode(utf8.decode(bytes));
    if (doc is! Map ||
        doc['schemaVersion'] != 2 ||
        doc['config'] is! Map ||
        doc['layers'] is! List ||
        (doc['layers'] as List).length > 64) {
      _unsupported();
    }
    final mounts = <String>[];
    final identity = <Object>[model, root, digest];
    void remember(String file) {
      final sig = files.posix.signature(file);
      if (sig == null) _unsupported();
      identity.add([file, sig]);
    }

    remember(resolved);
    if (old) {
      mounts.addAll(['--ro-bind', resolved, '/models/$manifest']);
    } else {
      if (resolved != '$blobRoot/sha256-$digest') _unsupported();
      mounts.addAll([
        '--ro-bind',
        resolved,
        '/models/blobs/sha256-$digest',
        '--symlink',
        '../../../../blobs/sha256-$digest',
        '/models/$manifest',
      ]);
    }
    var weights = 0;
    final seen = <String>{digest};
    for (final layer in [doc['config'], ...doc['layers'] as List]) {
      if (layer is! Map || layer['size'] is! int) _unsupported();
      final hash = RegExp(
        r'^sha256:([a-f0-9]{64})$',
      ).firstMatch(layer['digest'].toString())?[1];
      if (hash == null) _unsupported();
      if (layer['mediaType'] == 'application/vnd.ollama.image.model') weights++;
      if (!seen.add(hash)) continue;
      final file = '$blobRoot/sha256-$hash';
      final info = File(file).statSync();
      if (info.type != FileSystemEntityType.file ||
          info.size != layer['size'] ||
          File(file).resolveSymbolicLinksSync() != file) {
        _unsupported();
      }
      remember(file);
      mounts.addAll(['--ro-bind', file, '/models/blobs/sha256-$hash']);
    }
    if (weights != 1) _unsupported();
    if (session) {
      final config = doc['config'] as Map;
      final hash = (config['digest'] as String).substring(7);
      final bytes = files.bytes('$blobRoot/sha256-$hash', limit: 256 * 1024);
      if (bytes == null || sha256.convert(bytes).toString() != hash) {
        _unsupported();
      }
      final metadata = jsonDecode(utf8.decode(bytes));
      if (metadata is! Map ||
          [doc, metadata].any(
            (data) => data.keys.any(
              (key) => key.toString().toLowerCase().startsWith('remote'),
            ),
          )) {
        _unsupported();
      }
      final capabilities = metadata['capabilities'];
      if (capabilities is List && !capabilities.contains('completion')) {
        _unsupported();
      }
      return OllamaProbe._(digest, mounts, identity);
    }
    final binary = whichIn(
      'ollama',
      files.identity.environment['PATH'],
      absoluteOnly: true,
    );
    if (binary == null) _unsupported();
    final real = File(binary).resolveSymbolicLinksSync();
    if (files.credential(real) ||
        p.basename(real) != 'ollama' ||
        p.basename(p.dirname(real)) != 'bin') {
      _unsupported();
    }
    remember(real);
    mounts.addAll(['--ro-bind', real, '/opt/ollama/bin/ollama']);
    final library = p.join(p.dirname(p.dirname(real)), 'lib', 'ollama');
    if (Directory(library).existsSync()) {
      if (Directory(library).resolveSymbolicLinksSync() != library) {
        _unsupported();
      }
      remember(library);
      mounts.addAll(['--ro-bind', library, '/opt/ollama/lib/ollama']);
    }
    return OllamaProbe._(digest, mounts, identity);
  }
}

Future<Map<String, dynamic>> probeOllama(
  OllamaProbe probe,
  String model,
  Map<String, String> options,
  int smaller,
  List<String> codes,
  void Function(double) progress,
) async => privateProbe(
  mounts: [
    '--dir',
    '/models/blobs',
    '--dir',
    '/models/manifests',
    '--dir',
    '/models/manifests-v2',
    ...probe.mounts,
  ],
  input: {
    'model': model,
    'options': options,
    'smaller': smaller,
    'codes': codes,
    'digest': probe.digest,
  },
  progress: progress,
);
