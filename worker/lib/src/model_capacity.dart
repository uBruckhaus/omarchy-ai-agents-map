import 'dart:ffi';
import 'dart:io';
import 'package:ffi/ffi.dart';
import 'model_guard.dart';
import 'pc_facts.dart';
import 'provider_scans.dart';
import 'scan_files.dart';

/// Local physical memory in bytes. Missing readings stay unknown, while
/// zero available RAM is a valid observation. Never add separate cards.
Future<Map<String, int>> modelCapacity(
  ScanFiles files,
  ProviderScans providers,
) async {
  final result = <String, int>{};
  if (Platform.isWindows) {
    windowsRam(result);
  } else if (Platform.isLinux) {
    final text = files.text(
      '${providers.proc}/meminfo',
      limit: 65536,
      portion: 'head',
      allowRootOwned: true,
    );
    final ram = PcFacts.memory(text ?? '');
    final total = ram['MemTotal'];
    final available = ram['MemAvailable'];
    if (total != null && total > 0) result['ram_total'] = total;
    if (available != null &&
        available >= 0 &&
        (total == null || available <= total)) {
      result['ram_available'] = available;
    }
  }
  final (_, vram, _) = await GpuUsage(files, providers).totals();
  if (vram > 0) result['vram_total'] = vram;
  return result;
}

// Win32 MEMORYSTATUSEX layout, including the unused page file and
// virtual memory counters required for dwLength.
final class _MemoryStatus extends Struct {
  @Uint32()
  external int length;
  @Uint32()
  external int load;
  @Uint64()
  external int totalPhys;
  @Uint64()
  external int availPhys;
  @Array(5)
  external Array<Uint64> remaining;
}

void windowsRam(Map<String, int> result) {
  final status = calloc<_MemoryStatus>();
  try {
    status.ref.length = sizeOf<_MemoryStatus>();
    final query = DynamicLibrary.open('kernel32.dll')
        .lookupFunction<
          Int32 Function(Pointer<_MemoryStatus>),
          int Function(Pointer<_MemoryStatus>)
        >('GlobalMemoryStatusEx');
    if (query(status) == 0 || status.ref.totalPhys <= 0) return;
    result['ram_total'] = status.ref.totalPhys;
    result['ram_available'] = status.ref.availPhys;
  } on ArgumentError {
    // No API available. Model discovery can still continue.
  } finally {
    calloc.free(status);
  }
}
