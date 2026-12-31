import 'dart:io';
import 'package:maprisma_core/src/llama_tune.dart';
import 'package:maprisma_core/src/model_hub.dart';
import 'package:maprisma_core/src/identity.dart';
import 'package:maprisma_core/src/scan_files.dart';
import 'package:maprisma_core/src/strata.dart';
import 'package:test/test.dart';

void main() {
  test(
    'Strata uses only trusted programs inside the terminal installation',
    () async {
      final home = Directory.systemTemp.createTempSync();
      addTearDown(() => home.deleteSync(recursive: true));
      final facts = StrataFacts(
        ScanFiles(
          AppIdentity(
            environment: {'HOME': home.path, 'PATH': '${home.path}/bin'},
          ),
        ),
      );
      final bin = Directory('${home.path}/bin')..createSync();
      final real = File('${facts.dataDir}/terminal/1/bin/strata')
        ..createSync(recursive: true)
        ..writeAsStringSync('#!/bin/sh\nexit 1\n');
      final link = Link('${bin.path}/strata')..createSync(real.path);
      await Process.run('/usr/bin/chmod', ['700', real.path]);
      expect(facts.binary(), real.path);
      await Process.run('/usr/bin/chmod', ['775', real.path]);
      expect(facts.binary(), isNull);
      await Process.run('/usr/bin/chmod', ['700', real.path]);
      await Process.run('/usr/bin/chmod', ['777', real.parent.path]);
      expect(facts.binary(), isNull);
      await Process.run('/usr/bin/chmod', ['700', real.parent.path]);
      link.updateSync('/usr/bin/true');
      expect(facts.binary(), isNull);
      link.updateSync('${home.path}/gone');
      expect(facts.binary(), isNull);
    },
  );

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
