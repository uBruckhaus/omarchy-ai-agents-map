import 'dart:ffi';
import 'dart:io';
import 'dart:typed_data';

import 'package:ffi/ffi.dart';
import 'package:path/path.dart' as p;

import 'features/portable_posix.dart';
import 'windows_terminal.dart' show windowsBridge;

final _directory = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Int32, Pointer<Int32>),
      Pointer<Void> Function(Pointer<Utf16>, int, Pointer<Int32>)
    >('maprisma_model_directory');
final _open = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Int32, Pointer<Pointer<Void>>),
      Pointer<Void> Function(Pointer<Utf16>, int, Pointer<Pointer<Void>>)
    >('maprisma_model_open');
final _unpin = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'maprisma_history_unpin_directory',
    );
final _stat = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Pointer<Int64>),
      int Function(Pointer<Void>, Pointer<Int64>)
    >('maprisma_model_stat');
final _read = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Int64, Pointer<Uint8>, Uint32),
      int Function(Pointer<Void>, int, Pointer<Uint8>, int)
    >('maprisma_history_read');
final _append = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Pointer<Uint8>, Uint32),
      int Function(Pointer<Void>, Pointer<Uint8>, int)
    >('maprisma_model_append');
final _reset = windowsBridge
    .lookupFunction<Int32 Function(Pointer<Void>), int Function(Pointer<Void>)>(
      'maprisma_model_reset',
    );
final _flush = DynamicLibrary.open('kernel32.dll')
    .lookupFunction<Int32 Function(Pointer<Void>), int Function(Pointer<Void>)>(
      'FlushFileBuffers',
    );
final _publish = windowsBridge
    .lookupFunction<
      Uint32 Function(Pointer<Void>, Pointer<Utf16>, Int32),
      int Function(Pointer<Void>, Pointer<Utf16>, int)
    >('maprisma_model_publish');

String _path(String path) {
  if (!p.isAbsolute(path) ||
      path.contains('\x00') ||
      p
          .split(path)
          .skip(1)
          .any(
            (s) => s == '..' || s.endsWith(' ') || s.endsWith('.') && s != '.',
          )) {
    throw FileSystemException('Invalid download path', path);
  }
  return p.normalize(path);
}

bool trustedWindowsDirectory(String path, {bool create = false}) {
  try {
    return using((arena) {
      final exists = arena<Int32>();
      final pin = _directory(
        _path(path).toNativeUtf16(allocator: arena),
        create ? 1 : 0,
        exists,
      );
      if (pin == nullptr) throw StateError('Untrusted download folder: $path');
      _unpin(pin);
      if (create && exists.value == 0) {
        throw StateError('Cannot create download folder: $path');
      }
      return exists.value != 0;
    });
  } on FileSystemException {
    throw StateError('Invalid download folder: $path');
  }
}

typedef WindowsDownloadInfo = ({
  int mode,
  int uid,
  int size,
  int nlink,
  List<int> identity,
});

/// A descriptor holds the entire checked directory chain and the file.
/// Windows sharing rules exclude concurrent writers until close.
final class WindowsDownloadIo extends PortablePosix {
  final _files =
      <
        int,
        ({String path, Pointer<Void> file, Pointer<Void> pin, bool writable})
      >{};
  int _next = 1;

  @override
  int openAt(int dir, String path, int flags, [int mode = 0]) => using((arena) {
    if (dir != -100) throw const FileSystemException('Expected absolute path');
    final name = _path(path);
    final pin = arena<Pointer<Void>>();
    final writable = flags & 2 != 0;
    final file = _open(
      name.toNativeUtf16(allocator: arena),
      !writable
          ? 0
          : flags & 0x80 != 0
          ? 2
          : 1,
      pin,
    );
    if (file == nullptr) {
      throw FileSystemException('Unsafe, missing or busy download', name);
    }
    final fd = _next++;
    _files[fd] = (path: name, file: file, pin: pin.value, writable: writable);
    return fd;
  });

  @override
  void close(int fd) => _unpin(_files.remove(fd)!.pin);
  @override
  bool tryLockExclusive(int fd) => _files[fd]!.writable;
  @override
  WindowsDownloadInfo statFull(int fd) => using((arena) {
    final meta = arena<Int64>(3);
    if (_stat(_files[fd]!.file, meta) == 0) {
      throw const FileSystemException('Invalid download handle');
    }
    return (
      mode: 0x8180,
      uid: uid,
      size: meta[2],
      nlink: 1,
      identity: [meta[0], meta[1]],
    );
  });

  @override
  WindowsDownloadInfo? lstatOwn(String path) {
    try {
      final name = _path(path);
      for (final e in _files.entries) {
        if (p.equals(name, e.value.path)) return statFull(e.key);
      }
      if (FileSystemEntity.isDirectorySync(name)) {
        if (!trustedWindowsDirectory(name)) return null;
        return (mode: 0x41c0, uid: uid, size: 0, nlink: 1, identity: <int>[]);
      }
      final fd = openAt(-100, name, 0);
      try {
        return statFull(fd);
      } finally {
        close(fd);
      }
    } on FileSystemException {
      return null;
    }
  }

  @override
  Uint8List readAt(int fd, int offset, int length) => using((arena) {
    final bytes = arena<Uint8>(length);
    final n = _read(_files[fd]!.file, offset, bytes, length);
    if (n < 0) throw const FileSystemException('Download read failed');
    return Uint8List.fromList(bytes.asTypedList(n));
  });
  @override
  void write(int fd, List<int> bytes) => using((arena) {
    final buffer = arena<Uint8>(bytes.length);
    buffer.asTypedList(bytes.length).setAll(0, bytes);
    if (_append(_files[fd]!.file, buffer, bytes.length) == 0) {
      throw const FileSystemException('Download write failed');
    }
  });
  @override
  void truncate(int fd, int length) {
    if (length != 0 || _reset(_files[fd]!.file) == 0) {
      throw const FileSystemException('Cannot reset download');
    }
  }

  @override
  void sync(int fd) {
    if (_flush(_files[fd]!.file) == 0) {
      throw const FileSystemException('Cannot flush download');
    }
  }

  void discard(int fd) {
    if (_publish(_files[fd]!.file, nullptr, 0) != 0) {
      throw const FileSystemException('Cannot remove staging file');
    }
  }

  int publish(
    String from,
    String to,
    List<int>? expected, {
    bool replace = false,
    bool discardOnConflict = false,
  }) {
    final name = _path(from), target = _path(to);
    if (!p.equals(p.dirname(name), p.dirname(target)) ||
        p.equals(name, target)) {
      throw StateError('Invalid download destination');
    }
    final held = _files.entries
        .where((e) => p.equals(e.value.path, name) && e.value.writable)
        .firstOrNull;
    final fd = held?.key ?? openAt(-100, name, 2);
    try {
      final id = statFull(fd).identity;
      if (expected != null && id.join(':') != expected.join(':')) {
        throw StateError('Staging file changed');
      }
      final error = using(
        (arena) => _publish(
          _files[fd]!.file,
          target.toNativeUtf16(allocator: arena),
          replace ? 1 : 0,
        ),
      );
      if (error == 80 || error == 183) {
        if (discardOnConflict) discard(fd);
        return 17;
      }
      if (error != 0) {
        throw FileSystemException(
          'Cannot publish download',
          target,
          OSError('', error),
        );
      }
      return 0;
    } finally {
      if (held == null) close(fd);
    }
  }

  @override
  int renameNoReplace(String from, String to) => publish(from, to, null);
}
