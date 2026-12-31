import 'dart:convert';
import 'dart:ffi';
import 'dart:io';
import 'package:path/path.dart' as p;
import 'package:toml/toml.dart';
import 'identity.dart';
import 'posix_ffi.dart';
import 'windows_scan_files.dart';

/// Bounded, own-UID, nonblocking metadata/config reads. Credentials are never
/// decoded, including when a caller accidentally names one as a normal config.
final class ScanFiles {
  ScanFiles(this.identity, {Posix? posix})
    : posix = posix ?? Posix(),
      _provided = posix;
  final Posix? _provided;
  late final Posix metadata =
      _provided ?? (Platform.isWindows ? WindowsScanFiles() : posix);
  final AppIdentity identity;
  final Posix posix;
  static const credentialNames = {
    'auth.json',
    '.credentials.json',
    'credentials.json',
  };
  static final _libc = DynamicLibrary.open('libc.so.6');
  static final _fdopendir = _libc
      .lookupFunction<Pointer<Void> Function(Int), Pointer<Void> Function(int)>(
        'fdopendir',
      );
  static final _readdir = _libc
      .lookupFunction<
        Pointer<Uint8> Function(Pointer<Void>),
        Pointer<Uint8> Function(Pointer<Void>)
      >('readdir');
  static final _closedir = _libc
      .lookupFunction<Int Function(Pointer<Void>), int Function(Pointer<Void>)>(
        'closedir',
      );

  String expand(String path) => path == '~'
      ? identity.home
      : path.startsWith('~/')
      ? p.join(identity.home, path.substring(2))
      : path;
  bool credential(String path) => credentialNames.contains(
    Platform.isWindows ? p.basename(path).toLowerCase() : p.basename(path),
  );
  bool exists(String path) =>
      FileSystemEntity.typeSync(expand(path), followLinks: false) !=
      FileSystemEntityType.notFound;
  List<int>? bytes(
    String path, {
    int limit = 512 * 1024,
    bool follow = false,
    String portion = 'whole',
    bool allowRootOwned = false,
  }) {
    path = expand(path);
    if (credential(path) || !p.isAbsolute(path) || path.contains('\x00')) {
      return null;
    }
    if (!Platform.isLinux) {
      final type = FileSystemEntity.typeSync(path, followLinks: follow);
      if (type != FileSystemEntityType.file) return null;
      try {
        final f = File(path);
        final len = f.lengthSync();
        if (portion == 'whole') {
          if (len > limit) return null;
          return f.readAsBytesSync();
        }
        final raf = f.openSync();
        try {
          if (portion == 'head') {
            return raf.readSync(limit.clamp(0, len));
          }
          final start = len > limit ? len - limit : 0;
          raf.setPositionSync(start);
          return raf.readSync(len - start);
        } finally {
          raf.closeSync();
        }
      } on FileSystemException {
        return null;
      }
    }
    int? fd;
    try {
      // Reads match the reference: the kernel resolves the folders, the final
      // name is not followed (unless asked), and the opened file is checked.
      // The pinned, trusted-parent walk stays for private writes.
      fd = posix.openAt(
        -100,
        path,
        Posix.nonBlock | (follow ? 0 : Posix.noFollow),
      );
      final owner = posix.stat(fd).uid;
      if (owner != posix.uid && !(allowRootOwned && owner == 0)) {
        return null;
      }
      return portion == 'head'
          ? posix.readPrefix(fd, limit)
          : portion == 'tail'
          ? posix.readSuffix(fd, limit)
          : posix.readDescriptor(fd, limit);
    } on FileSystemException {
      return null;
    } finally {
      if (fd != null) posix.close(fd);
    }
  }

  String? text(
    String path, {
    int limit = 512 * 1024,
    bool follow = false,
    String portion = 'whole',
    bool allowRootOwned = false,
  }) {
    final data = bytes(
      path,
      limit: limit,
      follow: follow,
      portion: portion,
      allowRootOwned: allowRootOwned,
    );
    return data == null ? null : utf8.decode(data, allowMalformed: true);
  }

  final _bigJson = <String, (List<int>, Map<String, dynamic>)>{};

  Map<String, dynamic> json(
    String path, {
    int limit = 512 * 1024,
    bool comments = true,
  }) {
    // Large indexes (e.g. LM Studio's model cache) are parsed again only when
    // the file changed (device, inode, size, mtime, ctime). Read-only callers.
    if (limit > 1024 * 1024 && Platform.isLinux) {
      final signature = posix.lstatFull(expand(path))?.signature;
      final cached = _bigJson[path];
      if (signature != null &&
          cached != null &&
          cached.$1.length == signature.length &&
          [
            for (var i = 0; i < signature.length; i++)
              cached.$1[i] == signature[i],
          ].every((same) => same)) {
        return cached.$2;
      }
      final value = _json(path, limit, comments);
      if (signature != null) _bigJson[path] = (signature, value);
      return value;
    }
    return _json(path, limit, comments);
  }

  Map<String, dynamic> _json(String path, int limit, bool comments) =>
      jsonChecked(path, limit: limit, comments: comments).data;

  ({Map<String, dynamic> data, bool malformed}) jsonChecked(
    String path, {
    int limit = 512 * 1024,
    bool comments = true,
  }) {
    final source = text(path, limit: limit);
    if (source == null) {
      return (data: const {}, malformed: exists(path));
    }
    if (source.trim().isEmpty) {
      return (data: const {}, malformed: false);
    }
    try {
      final data = jsonDecode(comments ? stripJsonComments(source) : source);
      if (data is Map<String, dynamic>) {
        return (data: data, malformed: false);
      }
      return (data: const {}, malformed: true);
    } on FormatException {
      return (data: const {}, malformed: true);
    }
  }

  Map<String, dynamic> toml(String path) => tomlChecked(path).data;

  ({Map<String, dynamic> data, bool malformed}) tomlChecked(String path) {
    final source = text(path);
    if (source == null) {
      return (data: const {}, malformed: exists(path));
    }
    if (source.trim().isEmpty) {
      return (data: const {}, malformed: false);
    }
    try {
      return (data: TomlDocument.parse(source).toMap(), malformed: false);
    } on TomlException {
      return (data: const {}, malformed: true);
    } on FormatException {
      return (data: const {}, malformed: true);
    }
  }

  /// readdir stops at the bound; Directory.listSync would first allocate the
  /// entire directory. Linux dirent64 names start at byte 19 on supported ABIs.
  List<String> list(
    String path, {
    int limit = 4000,
    bool allowRootOwned = false,
  }) {
    if (!Platform.isLinux) {
      try {
        return Directory(
          expand(path),
        ).listSync(followLinks: false).take(limit).map((e) => e.path).toList();
      } on FileSystemException {
        return [];
      }
    }
    return listDirectory(
      posix,
      expand(path),
      limit: limit,
      allowRootOwned: allowRootOwned,
    );
  }
}

/// ScanFiles.list for any caller with a Posix: at most [limit] entries of a
/// folder of this account (or root's with [allowRootOwned]), read one at a
/// time (readdir stops at the bound); [] when it cannot be read, or the
/// FileSystemException itself with [rethrowUnreadable] (as listSync).
List<String> listDirectory(
  Posix posix,
  String path, {
  int limit = 4000,
  bool allowRootOwned = false,
  bool anyOwner = false,
  bool rethrowUnreadable = false,
}) {
  if (!p.isAbsolute(path) || path.contains('\x00') || limit <= 0) return [];
  if (!Platform.isLinux) {
    try {
      return Directory(
        path,
      ).listSync(followLinks: false).take(limit).map((e) => e.path).toList();
    } on FileSystemException {
      if (rethrowUnreadable) rethrow;
      return [];
    }
  }
  int? fd;
  Pointer<Void> directory = nullptr;
  final result = <String>[];
  try {
    fd = posix.openAt(-100, path, Posix.directory);
    final owner = posix.stat(fd).uid;
    if (!anyOwner && owner != posix.uid && !(allowRootOwned && owner == 0)) {
      return [];
    }
    directory = ScanFiles._fdopendir(fd);
    if (directory == nullptr) return [];
    fd = null; // owned by DIR after successful fdopendir
    while (result.length < limit) {
      final record = ScanFiles._readdir(directory);
      if (record == nullptr) break;
      final length = (record + 16).cast<Uint16>().value;
      if (length < 20 || length > 4096) break;
      final data = (record + 19).asTypedList(length - 19);
      final end = data.indexOf(0);
      if (end < 0) break;
      final name = utf8.decode(data.sublist(0, end), allowMalformed: true);
      if (name != '.' && name != '..') result.add(p.join(path, name));
    }
    return result;
  } on FileSystemException {
    if (rethrowUnreadable) rethrow;
    return [];
  } finally {
    if (directory != nullptr) ScanFiles._closedir(directory);
    if (fd != null) posix.close(fd);
  }
}

String stripJsonComments(String text) {
  final out = StringBuffer();
  var inside = false;
  for (var i = 0; i < text.length; i++) {
    final c = text[i];
    if (inside) {
      out.write(c);
      if (c == r'\' && i + 1 < text.length) {
        out.write(text[++i]);
      } else if (c == '"') {
        inside = false;
      }
    } else if (c == '"') {
      inside = true;
      out.write(c);
    } else if (text.startsWith('//', i)) {
      while (i < text.length && text[i] != '\n') {
        i++;
      }
      out.write('\n');
    } else if (text.startsWith('/*', i)) {
      final end = text.indexOf('*/', i + 2);
      i = end < 0 ? text.length : end + 1;
    } else {
      out.write(c);
    }
  }
  return out.toString().replaceAllMapped(RegExp(r',\s*([}\]])'), (m) => m[1]!);
}

/// Directory.listSync(followLinks: false) with a bound: at most [limit]
/// entries, read one at a time in the folder's own order (listSync would
/// first allocate the entire directory). Throws FileSystemException when the
/// folder cannot be read, as listSync does.
List<FileSystemEntity> headEntries(String folder, int limit, [Posix? posix]) {
  if (!p.isAbsolute(folder) ||
      FileSystemEntity.typeSync(folder) != FileSystemEntityType.directory) {
    throw FileSystemException('not a folder', folder);
  }
  return [
    for (final path in listDirectory(
      posix ?? Posix(),
      folder,
      limit: limit,
      anyOwner: true,
      rethrowUnreadable: true,
    ))
      switch (FileSystemEntity.typeSync(path, followLinks: false)) {
        FileSystemEntityType.directory => Directory(path),
        FileSystemEntityType.link => Link(path),
        _ => File(path),
      },
  ];
}
