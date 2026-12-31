import 'dart:io';
import 'dart:math' as math;

typedef TuningSample = ({bool hot, Map<String, dynamic> readings});

bool tuningTooHot({String root = '/sys/class/hwmon'}) =>
    readTuningSensors(root: root).hot;

/// Sample once for both the guard and history. Temperatures reflect the
/// hottest sensor of each kind, including integrated GPUs. VRAM, load and power
/// belong to the same largest-VRAM device, as in GpuUsage.
TuningSample readTuningSensors({String root = '/sys/class/hwmon'}) {
  final values = <String, dynamic>{};
  var hot = false;
  if (!Platform.isLinux) return (hot: false, readings: values);

  String read(String path) {
    try {
      return File(path).readAsStringSync().trim();
    } on FileSystemException {
      return '';
    } on FormatException {
      return '';
    }
  }

  Iterable<FileSystemEntity> entries(String path) {
    try {
      return Directory(path).listSync();
    } on FileSystemException {
      // A device can disappear during the scan. Keep checking the rest.
      return const [];
    }
  }

  void maximum(String key, int milli) {
    final celsius = milli / 1000;
    values[key] = math.max(values[key] as double? ?? celsius, celsius);
  }

  var largest = -1;
  for (final device in entries(root)) {
    final base = device.path;
    final name = read('$base/name');
    final gpu = name == 'amdgpu' || name == 'nouveau';
    if (!gpu &&
        !const {
          'k10temp',
          'zenpower',
          'coretemp',
          'x86_pkg_temp',
        }.contains(name)) {
      continue;
    }
    for (final sensor in entries(base)) {
      if (!RegExp(r'/temp\d+_input$').hasMatch(sensor.path)) continue;
      final now = int.tryParse(read(sensor.path));
      if (now == null) continue;
      final prefix = sensor.path.substring(0, sensor.path.length - 5);
      final crit = int.tryParse(read('${prefix}crit'));
      final cutoff = gpu ? 95000 : 85000;
      if (now >= cutoff ||
          crit != null && crit >= 50000 && now >= crit - 10000) {
        hot = true;
      }
      final key = !gpu
          ? 'cpu_c'
          : switch (read('${prefix}label').toLowerCase()) {
              'junction' || 'hotspot' || 'hot spot' => 'hotspot_c',
              'mem' || 'vram' || 'memory' => 'vram_c',
              _ => 'gpu_c',
            };
      maximum(key, now);
    }
    if (!gpu) continue;
    final total = int.tryParse(read('$base/device/mem_info_vram_total')) ?? 0;
    if (total <= largest) continue;
    largest = total;
    // Do not mix the previous device's counters into this one.
    values.remove('vram_used');
    values.remove('power_w');
    values.remove('gpu_busy_percent');
    final busy = int.tryParse(read('$base/device/gpu_busy_percent'), radix: 10);
    if (busy != null && busy >= 0 && busy <= 100) {
      values['gpu_busy_percent'] = busy;
    }
    if (total > 0) {
      values['vram_total'] = total;
      final used = int.tryParse(read('$base/device/mem_info_vram_used'));
      if (used != null && used >= 0 && used <= total) {
        values['vram_used'] = used;
      }
    }
    final power =
        int.tryParse(read('$base/power1_average')) ??
        int.tryParse(read('$base/power1_input'));
    if (power != null && power >= 0) values['power_w'] = power / 1000000;
  }
  if (values.isNotEmpty) {
    values['timestamp'] = DateTime.now().toUtc().toIso8601String();
  }
  return (hot: hot, readings: values);
}
