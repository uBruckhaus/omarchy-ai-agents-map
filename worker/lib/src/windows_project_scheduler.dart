import 'dart:convert';
import 'dart:io';
import 'package:path/path.dart' as p;
import 'desktop_schedules.dart';
import 'identity.dart';
import 'protocol.dart';
import 'windows_terminal.dart' show windowsSystemDirectory;

// All variable values travel as JSON data, never as PowerShell source.
const _manager = r'''
$ErrorActionPreference='Stop'
$request=$env:MAPRISMA_SCHEDULE_REQUEST | ConvertFrom-Json
$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$prefix="Maprisma-$sid-$($request.store)-"
$service=New-Object -ComObject Schedule.Service
$service.Connect()
$folder=$service.GetFolder('\')
$source="Maprisma Projects $sid $($request.store)"
if($request.op -eq 'list'){
  foreach($task in $folder.GetTasks(1)){
    if($task.Name.StartsWith($prefix) -and $task.Definition.RegistrationInfo.Source -eq $source){
      $task.Name.Substring($prefix.Length)
    }
  }
  exit
}
$name=$prefix+$request.id
$existing=$null
try{$existing=$folder.GetTask($name)}catch{if($_.Exception.HResult -ne -2147024894){throw}}
if($existing -and $existing.Definition.RegistrationInfo.Source -ne $source){throw 'Task name already in use'}
if($request.op -eq 'remove'){
  if($existing){$folder.DeleteTask($name,0)}
  exit
}
$task=$service.NewTask(0)
$task.RegistrationInfo.Source=$source
$task.Principal.UserId=$sid
$task.Principal.LogonType=3
$task.Settings.StartWhenAvailable=$true
$task.Settings.DisallowStartIfOnBatteries=$false
$task.Settings.StopIfGoingOnBatteries=$false
foreach($trigger in $request.triggers){
  $t=$task.Triggers.Create($trigger.kind)
  $t.StartBoundary=(Get-Date -Format yyyy-MM-dd)+'T'+$trigger.time
  if($trigger.kind -eq 2){$t.DaysInterval=1}
  if($trigger.kind -eq 3){$t.WeeksInterval=1;$t.DaysOfWeek=$trigger.days}
  if($trigger.kind -eq 4){
    $t.MonthsOfYear=$trigger.months
    if($trigger.last){$t.RunOnLastDayOfMonth=$true}else{$t.DaysOfMonth=$trigger.days}
  }
}
$action=$task.Actions.Create(0)
$action.Path=$request.exe
$action.Arguments='schedule-run '+$request.id+' '+$request.pins
$null=$folder.RegisterTaskDefinition($name,$task,6,$sid,$null,3)
''';

List<Map<String, dynamic>> windowsTriggers(List<String> calendar) {
  if (calendar.isEmpty) throw ServiceError('project_schedule_invalid');
  const weekdays = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  final result = <Map<String, dynamic>>[];
  for (final line in calendar) {
    final match = RegExp(
      r'^(?:([A-Za-z,]+) )?\*-(\*|[0-9,]+)(?:-(\*|[0-9]+)|(~01)) ([0-9]{2})(?:/([0-9]+))?:([0-9]{2}):00$',
    ).firstMatch(line);
    if (match == null) throw ServiceError('project_schedule_invalid');
    final days = match[1],
        months = match[2]!,
        day = match[3],
        last = match[4] != null;
    final step = int.tryParse(match[6] ?? '24') ?? 0;
    if (step < 1 || step > 24) throw ServiceError('project_schedule_invalid');
    if (int.parse(match[5]!) > 23 ||
        int.parse(match[7]!) > 59 ||
        days != null &&
            (months != '*' ||
                day != '*' ||
                days.split(',').any((d) => !weekdays.contains(d))) ||
        months != '*' &&
            (day == '*' ||
                months
                    .split(',')
                    .any(
                      (m) => (int.tryParse(m) ?? 0) < 1 || int.parse(m) > 12,
                    )) ||
        day != null &&
            day != '*' &&
            ((int.tryParse(day) ?? 0) < 1 || int.parse(day) > 31)) {
      throw ServiceError('project_schedule_invalid');
    }
    for (var hour = int.parse(match[5]!); hour < 24; hour += step) {
      final time = "${hour.toString().padLeft(2, '0')}:${match[7]}:00";
      if (days != null) {
        result.add({
          'kind': 3,
          'time': time,
          'days': days
              .split(',')
              .fold<int>(0, (mask, d) => mask | (1 << weekdays.indexOf(d))),
        });
      } else if (last || day != '*') {
        result.add({
          'kind': 4,
          'time': time,
          'months': months == '*'
              ? 4095
              : months
                    .split(',')
                    .fold<int>(
                      0,
                      (mask, m) => mask | (1 << (int.parse(m) - 1)),
                    ),
          'last': last,
          'days': last ? 0 : 1 << (int.parse(day!) - 1),
        });
      } else {
        result.add({'kind': 2, 'time': time});
      }
    }
  }
  return result;
}

const _windowsPinKeys = {
  ...scheduleEnvironmentKeys,
  'APPDATA',
  'LOCALAPPDATA',
  'USERPROFILE',
  'HOME',
};
String encodeWindowsScheduleEnvironment(Map<String, String> environment) =>
    base64Url.encode(
      utf8.encode(
        jsonEncode({
          for (final key in _windowsPinKeys)
            if (environment[key] != null) key: environment[key],
        }),
      ),
    );

Map<String, String> decodeWindowsScheduleEnvironment(String encoded) {
  final values = jsonDecode(utf8.decode(base64Url.decode(encoded)));
  if (values is! Map<String, dynamic> ||
      values.entries.any(
        (e) => !_windowsPinKeys.contains(e.key) || e.value is! String,
      )) {
    throw const FormatException('Invalid scheduled environment');
  }
  return values.cast<String, String>();
}

final class WindowsProjectScheduler implements ProjectScheduler {
  WindowsProjectScheduler(Map<String, String> environment)
    : identity = AppIdentity(environment: environment);
  final AppIdentity identity;
  String get store => scheduleStoreTag(identity.dataDir);

  Future<String> _request(
    String op, {
    String? id,
    List<String>? calendar,
  }) async {
    if (id != null && !RegExp(r'^[0-9a-f]{32}$').hasMatch(id)) {
      throw ServiceError('project_schedule_invalid');
    }
    final program = p.join(appFolder(), 'lib', 'maprisma-core.exe');
    if (op == 'install' && !File(program).existsSync()) {
      throw ServiceError(
        'project_schedule_unavailable',
        'Missing Maprisma worker',
      );
    }
    final shell = p.join(
      windowsSystemDirectory,
      'WindowsPowerShell',
      'v1.0',
      'powershell.exe',
    );
    final result = await Process.run(
      shell,
      ['-NoProfile', '-NonInteractive', '-Command', _manager],
      environment: {
        'MAPRISMA_SCHEDULE_REQUEST': jsonEncode({
          'op': op,
          'id': id,
          'store': store,
          'exe': program,
          if (op == 'install')
            'pins': encodeWindowsScheduleEnvironment(
              identity.childEnvironment(),
            ),
          if (calendar != null) 'triggers': windowsTriggers(calendar),
        }),
      },
    );
    if (result.exitCode != 0) {
      throw ServiceError(
        'project_schedule_unavailable',
        result.stderr.toString().split('\n').first,
      );
    }
    return result.stdout.toString();
  }

  @override
  Future<void> install(String id, List<String> calendar) async {
    await _request('install', id: id, calendar: calendar);
  }

  @override
  Future<void> remove(String id) async {
    await _request('remove', id: id);
  }

  @override
  Future<Set<String>> installed() async => (await _request(
    'list',
  )).split(RegExp(r'\s+')).where(RegExp(r'^[0-9a-f]{32}$').hasMatch).toSet();
  @override
  void notify(String title, String body) {
    stderr.writeln('$title — $body');
  }
}
