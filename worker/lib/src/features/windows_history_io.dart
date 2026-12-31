import 'dart:ffi';
import 'dart:io';
import 'dart:typed_data';

import 'package:ffi/ffi.dart';
import 'package:path/path.dart' as p;

import '../posix_ffi.dart';
import '../windows_terminal.dart' show windowsBridge;
import '../windows_config.dart';
import 'portable_posix.dart';

/// Activity import reads metadata and data from owner-checked Windows handles.
final class WindowsHistoryIo extends PortablePosix {
  static final _open = windowsBridge
      .lookupFunction<
        Pointer<Void> Function(Pointer<Utf16>, Int32, Pointer<Int64>),
        Pointer<Void> Function(Pointer<Utf16>, int, Pointer<Int64>)
      >('maprisma_history_open');
  static final _read = windowsBridge
      .lookupFunction<
        Int32 Function(Pointer<Void>, Int64, Pointer<Uint8>, Uint32),
        int Function(Pointer<Void>, int, Pointer<Uint8>, int)
      >('maprisma_history_read');
  static final _pin = windowsBridge
      .lookupFunction<
        Pointer<Void> Function(Pointer<Utf16>),
        Pointer<Void> Function(Pointer<Utf16>)
      >('maprisma_history_pin_directory');
  static final _unpin = windowsBridge
      .lookupFunction<
        Void Function(Pointer<Void>),
        void Function(Pointer<Void>)
      >('maprisma_history_unpin_directory');
  final _directories = <int, Pointer<Void>>{};
  static final _tryLock = windowsBridge
      .lookupFunction<
        Uint32 Function(Pointer<Void>),
        int Function(Pointer<Void>)
      >('maprisma_history_try_lock');
  static final _close = DynamicLibrary.open('kernel32.dll')
      .lookupFunction<
        Int32 Function(Pointer<Void>),
        int Function(Pointer<Void>)
      >('CloseHandle');
  static const _epoch = 116444736000000000;
  final _sources = <int, ({Pointer<Void> handle, List<int> meta})>{};
  var _nextSource = -101;

  ({Pointer<Void> handle, List<int> meta})? _source(
    String path, {
    bool read = false,
  }) {
    if (!p.isAbsolute(path) || path.contains('\x00')) return null;
    return using((arena) {
      final buffer = arena<Int64>(7);
      final handle = _open(
        p.normalize(path).toNativeUtf16(allocator: arena),
        read ? 1 : 0,
        buffer,
      );
      if (handle == nullptr && read && (buffer[0] == -2 || buffer[0] == -3)) {
        throw FileSystemException('File not found', path, const OSError('', 2));
      }
      return handle == nullptr
          ? null
          : (handle: handle, meta: List<int>.of(buffer.asTypedList(7)));
    });
  }

  List<int>? _metadata(String path) {
    final source = _source(path);
    if (source == null) return null;
    _close(source.handle);
    return source.meta;
  }

  @override
  ({int sec, int nsec, int mode, int uid, List<int> signature})? lstatFull(
    String path, {
    bool follow = false,
  }) {
    final m = _metadata(path);
    if (m == null) return null;
    final ticks = m[5] - _epoch;
    return (
      sec: ticks ~/ 10000000,
      nsec: (ticks % 10000000) * 100,
      mode: (m[0] & 16) != 0 ? 0x4000 : 0x8000,
      uid: uid,
      signature: m,
    );
  }

  @override
  DateTime? birthTime(String path) {
    final m = _metadata(path);
    return m == null
        ? null
        : DateTime.fromMicrosecondsSinceEpoch(
            (m[4] - _epoch) ~/ 10,
            isUtc: true,
          );
  }

  @override
  int privateDirectory(String absolute) {
    final path = p.normalize(absolute);
    final pin = using((arena) => _pin(path.toNativeUtf16(allocator: arena)));
    if (pin == nullptr) {
      throw FileSystemException('Cannot pin activity log directory', path);
    }
    try {
      final fd = super.privateDirectory(path);
      _directories[fd] = pin;
      return fd;
    } catch (_) {
      _unpin(pin);
      rethrow;
    }
  }

  @override
  void createReadWriteFile(File file) {
    // A competing importer may win creation. Never replace a live lock.
    try {
      createWindowsConfig(file.path, bytes: const []);
    } on FileSystemException {
      final meta = _metadata(file.path);
      if (meta == null || meta[0] & 16 != 0) rethrow;
    }
  }

  // The reader accepts only this account's files. Keep that owner when
  // replacing a day log or import state even under an elevated token.
  @override
  void atomicWrite(String path, List<int> bytes) {
    final type = FileSystemEntity.typeSync(path, followLinks: false);
    if (type != FileSystemEntityType.notFound &&
        (type != FileSystemEntityType.file || _metadata(path) == null)) {
      throw FileSystemException('Unsafe history target', path);
    }
    createWindowsConfig(
      path,
      bytes: bytes,
      replace: type == FileSystemEntityType.file,
    );
  }

  @override
  int openAt(int dir, String path, int flags, [int mode = 0]) {
    if (dir != -100 || flags != (Posix.noFollow | Posix.nonBlock)) {
      return super.openAt(dir, path, flags, mode);
    }
    final source = _source(path, read: true);
    if (source == null) {
      throw FileSystemException('Cannot open owned history file', path);
    }
    final fd = _nextSource--;
    _sources[fd] = source;
    return fd;
  }

  /// Stable across appends, unlike a cache key based on the modification time.
  String sourceIdentity(int fd) {
    final meta = _sources[fd]!.meta;
    return [meta[1], meta[2], meta[4]].join(':');
  }

  @override
  ({int mode, int uid, int size}) stat(int fd) {
    final s = _sources[fd];
    return s == null
        ? super.stat(fd)
        : (mode: 0x8000, uid: uid, size: s.meta[3]);
  }

  @override
  Uint8List readAt(int fd, int offset, int length) {
    final s = _sources[fd];
    if (s == null) return super.readAt(fd, offset, length);
    if (length == 0) return Uint8List(0);
    return using((arena) {
      final bytes = arena<Uint8>(length);
      final count = _read(s.handle, offset, bytes, length);
      if (count != length) {
        throw const FileSystemException('History changed during read');
      }
      return Uint8List.fromList(bytes.asTypedList(count));
    });
  }

  @override
  Uint8List readRegular(String path, int limit, {bool follow = false}) {
    final fd = openAt(-100, path, Posix.noFollow | Posix.nonBlock);
    try {
      return readDescriptor(fd, limit);
    } finally {
      close(fd);
    }
  }

  @override
  bool tryLockExclusive(int fd) {
    final s = _sources[fd];
    if (s == null) return super.tryLockExclusive(fd);
    final error = _tryLock(s.handle);
    if (error == 33) return false; // ERROR_LOCK_VIOLATION
    if (error != 0) {
      throw FileSystemException(
        'Cannot lock history file',
        '',
        OSError('', error),
      );
    }
    return true;
  }

  @override
  void close(int fd) {
    final s = _sources.remove(fd);
    if (s == null) {
      try {
        super.close(fd);
      } finally {
        final pin = _directories.remove(fd);
        if (pin != null) _unpin(pin);
      }
    } else {
      _close(s.handle);
    }
  }
}
