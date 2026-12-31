import 'dart:ffi';
import 'dart:io';
import 'dart:typed_data';
import 'package:ffi/ffi.dart';
import 'features/portable_posix.dart';
import 'windows_terminal.dart' show windowsBridge;

final _open = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Int32, Pointer<Uint64>),
      Pointer<Void> Function(Pointer<Utf16>, int, Pointer<Uint64>)
    >('owned_open');
final _openModel = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int64>),
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int64>)
    >('maprisma_gguf_open');
final _read = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Int64, Pointer<Uint8>, Uint32),
      int Function(Pointer<Void>, int, Pointer<Uint8>, int)
    >('owned_read');
final _close = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'owned_close',
    );

class WindowsScanFiles extends PortablePosix {
  final _reading = <int, Pointer<Void>>{};
  int _next = -1;
  T? _withFile<T>(
    String path,
    bool data,
    T Function(Pointer<Void>, List<int>) action, {
    bool follow = false,
  }) => using((arena) {
    final metadata = arena<Uint64>(7);
    final handle = _open(
      path.toNativeUtf16(allocator: arena),
      (data ? 1 : 0) | (follow ? 2 : 0),
      metadata,
    );
    if (handle == nullptr) return null;
    try {
      return action(handle, metadata.asTypedList(7).toList());
    } finally {
      _close(handle);
    }
  });

  @override
  ({int sec, int nsec, int mode, int uid, List<int> signature})? lstatFull(
    String path, {
    bool follow = false,
  }) => _withFile(path, false, (_, m) {
    final ticks = m[4] - 116444736000000000;
    return (
      sec: ticks ~/ 10000000,
      nsec: (ticks % 10000000) * 100,
      mode: m[5] & 16 != 0 ? 0x4000 : 0x8000,
      uid: uid,
      signature: m,
    );
  }, follow: follow);

  @override
  List<int>? signature(String path) => lstatFull(path)?.signature;

  /// Reads only the requested ranges from one checked local model handle.
  T readModel<T>(String path, T Function(int, int) read) => using((arena) {
    final size = arena<Int64>();
    final handle = _openModel(path.toNativeUtf16(allocator: arena), size);
    if (handle == nullptr) {
      throw const FormatException('not a local model file');
    }
    final id = _next--;
    _reading[id] = handle;
    try {
      return read(id, size.value);
    } finally {
      _reading.remove(id);
      _close(handle);
    }
  });

  @override
  T? readChecked<T>(
    String path,
    T Function(int, int) read, {
    List<int>? expected,
  }) => _withFile<T?>(path, true, (handle, m) {
    if (m[5] & 16 != 0 ||
        expected != null &&
            (expected.length < 3 ||
                expected[0] != m[0] ||
                expected[1] != m[1] ||
                expected[2] != m[2])) {
      return null;
    }
    final id = _next--;
    _reading[id] = handle;
    try {
      return read(id, m[3]);
    } finally {
      _reading.remove(id);
    }
  });

  @override
  Uint8List readAt(int fd, int offset, int length) {
    final h = _reading[fd];
    if (h == null) return super.readAt(fd, offset, length);
    return using((arena) {
      final buffer = arena<Uint8>(length + 1);
      var total = 0;
      while (total < length) {
        final count = _read(h, offset + total, buffer + total, length - total);
        if (count < 0) {
          throw const FileSystemException('Cannot read checked file');
        }
        if (count == 0) break;
        total += count;
      }
      return Uint8List.fromList(buffer.asTypedList(total));
    });
  }
}
