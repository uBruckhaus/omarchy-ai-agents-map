import 'dart:ffi';
import 'dart:io';
import 'dart:math';
import 'package:ffi/ffi.dart';
import 'package:path/path.dart' as p;
import 'windows_terminal.dart';

final _create = windowsBridge
    .lookupFunction<
      Uint32 Function(
        Pointer<Utf16>,
        Pointer<Utf16>,
        Pointer<Uint8>,
        Uint32,
        Int32,
        Int32,
      ),
      int Function(
        Pointer<Utf16>,
        Pointer<Utf16>,
        Pointer<Uint8>,
        int,
        int,
        int,
      )
    >('maprisma_config_create');

void createWindowsConfig(
  String path, {
  List<int>? bytes,
  bool replace = false,
}) {
  if (path.contains('\x00') ||
      !p.isAbsolute(path) ||
      (bytes?.length ?? 0) > 0xffffffff) {
    throw FileSystemException('Invalid configuration path or size', path);
  }
  final name = p.normalize(path);
  final random = Random.secure();
  final temp = p.join(
    p.dirname(name),
    '.maprisma-${random.nextInt(1 << 32)}-${random.nextInt(1 << 32)}.tmp',
  );
  using((arena) {
    final data = arena<Uint8>(max(1, bytes?.length ?? 0));
    if (bytes != null) data.asTypedList(bytes.length).setAll(0, bytes);
    final error = _create(
      name.toNativeUtf16(allocator: arena),
      temp.toNativeUtf16(allocator: arena),
      data,
      bytes?.length ?? 0,
      bytes == null ? 1 : 0,
      replace ? 1 : 0,
    );
    if (error != 0) {
      throw FileSystemException(
        'Cannot create private configuration',
        name,
        OSError('', error),
      );
    }
  });
}

final _pinRead = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int32>),
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int32>)
    >('maprisma_config_pin_read');
final _unpinRead = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'maprisma_history_unpin_directory',
    );

T withTrustedWindowsConfig<T>(String path, T Function(bool exists) read) {
  if (path.contains('\x00') ||
      !p.isAbsolute(path) ||
      p.split(path).contains('..')) {
    throw FileSystemException('Invalid provider configuration path', path);
  }
  return using((arena) {
    final exists = arena<Int32>();
    final pin = _pinRead(
      p.normalize(path).toNativeUtf16(allocator: arena),
      exists,
    );
    if (pin == nullptr) {
      throw FileSystemException(
        'Unsafe or unavailable provider configuration',
        path,
      );
    }
    try {
      return read(exists.value != 0);
    } finally {
      _unpinRead(pin);
    }
  });
}

final _pinDirectory = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>),
      Pointer<Void> Function(Pointer<Utf16>)
    >('maprisma_history_pin_directory');

/// Create missing directories one component at a time. Hold each component
/// against replacement until the synchronous settings transaction completes.
T withPinnedWindowsDirectory<T>(String path, T Function() body) {
  if (!p.isAbsolute(path) ||
      path.contains('\x00') ||
      p.split(path).contains('..')) {
    throw FileSystemException('Invalid settings directory', path);
  }
  return using((arena) {
    final pin = _pinDirectory(
      p.normalize(path).toNativeUtf16(allocator: arena),
    );
    if (pin == nullptr) {
      throw FileSystemException('Unsafe settings directory', path);
    }
    try {
      return body();
    } finally {
      _unpinRead(pin);
    }
  });
}

final _privateAcl = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Utf16>),
      int Function(Pointer<Utf16>)
    >('maprisma_private_directory_acl');

void protectWindowsStore(String path) {
  if (!p.isAbsolute(path) ||
      path.contains('\x00') ||
      p.split(path).contains('..')) {
    throw FileSystemException('Invalid private directory', path);
  }
  using((arena) {
    if (_privateAcl(p.normalize(path).toNativeUtf16(allocator: arena)) == 0) {
      throw FileSystemException('Unable to restrict Windows folder ACL', path);
    }
  });
}

final _pinScreenshots = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>),
      Pointer<Void> Function(Pointer<Utf16>)
    >('maprisma_screenshot_directory');

/// Keep the checked Windows screenshot folder and its ancestors open until
/// the caller has finished writing the picture or its note.
void Function() pinWindowsScreenshotFolder(String path) {
  if (!p.isAbsolute(path) ||
      path.contains('\x00') ||
      p.split(path).contains('..')) {
    throw FileSystemException('Invalid screenshot folder', path);
  }
  final pin = using(
    (arena) =>
        _pinScreenshots(p.normalize(path).toNativeUtf16(allocator: arena)),
  );
  if (pin == nullptr) {
    throw FileSystemException('Screenshot folder is not private', path);
  }
  var closed = false;
  return () {
    if (!closed) _unpinRead(pin);
    closed = true;
  };
}
