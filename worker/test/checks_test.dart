import 'dart:io';
import 'package:maprisma_core/src/llama_tune.dart';
import 'package:maprisma_core/src/model_hub.dart';
import 'package:test/test.dart';

void main() {
  test(
    'local probes reject redirection, other paths and nonlocal addresses',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final paths = <String>[];
      final base = 'http://127.0.0.1:${server.port}';
      server.listen((req) async {
        paths.add(req.uri.path);
        if (req.uri.path == '/models') {
          req.response.statusCode = 302;
          req.response.headers.set(
            HttpHeaders.locationHeader,
            '$base/unexpected',
          );
        } else {
          req.response.write('{"models":[]}');
        }
        await req.response.close();
      });
      final tune = LlamaTuner(home: '/tmp', environment: {});
      expect(await tune.fetch('$base/models'), isNull);
      expect(
        await tune.fetch('http://192.0.2.1:${server.port}/models'),
        isNull,
      );
      expect(await tune.fetch('$base/unexpected'), isNull);
      expect(await tune.fetch('$base/api/ps'), '{"models":[]}');
      expect(paths, ['/models', '/api/ps']);
    },
  );
  test('reject a writable executable or directory', () async {
    final tmp = Directory.systemTemp.createTempSync();
    addTearDown(() => tmp.deleteSync(recursive: true));
    final file = File('${tmp.path}/tool')..writeAsStringSync('#!/bin/sh\n');
    await Process.run('/usr/bin/chmod', ['700', file.path]);
    expect(trustedTuneProgram(file.path), isTrue);
    await Process.run('/usr/bin/chmod', ['777', file.path]);
    expect(trustedTuneProgram(file.path), isFalse);
    await Process.run('/usr/bin/chmod', ['700', file.path]);
    await Process.run('/usr/bin/chmod', ['777', tmp.path]);
    expect(trustedTuneProgram(file.path), isFalse);
  });
  test(
    'benchmark children stay in the cancellable worker process group',
    () async {
      final (out, ok) = await boundedOutput([
        '/usr/bin/python3',
        '-c',
        'import os; print(os.getpgrp(),os.getpgid(os.getppid()))',
      ], stopOnWorkerExit: true);
      expect(ok, isTrue);
      final pair = String.fromCharCodes(out).trim().split(' ');
      expect(pair[0], pair[1]);
    },
  );
}
