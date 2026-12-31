import 'dart:io';

import 'package:path/path.dart' as p;

/// Single-turn agents run with a fresh profile in the benchmark namespace.
/// Arguments are passed verbatim. The caller serializes files as JSON.
void configureBenchmarkCli({
  required String agent,
  required String binary,
  required String home,
  required String model,
  required int context,
  required String prompt,
  required bool read,
  required String url,
  required String provider,
  required List<String> args,
  required Map<String, Object> files,
  required List<String> mounts,
}) {
  switch (agent) {
    case 'opencode':
      final selection = '$provider/$model';
      files['.config/opencode/opencode.json'] = {
        'model': selection,
        'small_model': selection,
        'enabled_providers': [provider],
        'autoupdate': false,
        'share': 'disabled',
        'permission': {'*': 'deny', if (read) 'read': 'allow'},
        'provider': {
          provider: {
            'npm': '@ai-sdk/openai-compatible',
            'name': 'Local benchmark',
            'options': {'baseURL': url, 'apiKey': 'local'},
            'models': {
              model: {
                'name': model,
                'limit': {'context': context, 'output': 128},
              },
            },
          },
        },
      };
      mounts.addAll([
        for (final name in [
          'OPENCODE_DISABLE_MODELS_FETCH',
          'OPENCODE_DISABLE_AUTOUPDATE',
          'OPENCODE_DISABLE_DEFAULT_PLUGINS',
        ]) ...['--setenv', name, '1'],
      ]);
      args.addAll([
        'run',
        '--standalone',
        '--title',
        'Benchmark',
        '--model',
        selection,
        prompt,
      ]);
    case 'dsh':
      final modules = dshBenchmarkModules(home, binary);
      if (modules == null) {
        throw const FormatException(
          'Unsupported DeepSeek Harness installation',
        );
      }
      mounts.addAll(['--ro-bind', modules, '/cli/node_modules']);
      files['.dsh/profiles/headless/cordis.patch.yml'] = [
        {'id': 'session-title-llm', 'disabled': true},
        {
          'id': 'llm-pi-ai',
          'name': '@deepseek-ai/dsh-llm-pi-ai',
          'config': {
            'providers': {
              provider: {
                'displayName': 'Local benchmark',
                'api': 'openai-completions',
                'baseURL': url,
                'headers': {'Authorization': 'Bearer local'},
                'models': [
                  {'id': model, 'contextWindow': context},
                ],
              },
            },
          },
        },
        {
          'id': 'agent-default-model',
          'name': '@deepseek-ai/dsh-agent-default-model',
          'config': {'provider': provider, 'model': model},
        },
      ];
      args.addAll([
        'headless',
        '--permission-mode',
        'read-only',
        '--approval-policy',
        'never',
        prompt,
      ]);
    default:
      throw const FormatException('Unsupported benchmark CLI');
  }
}

/// A private profile alone does not ensure the headless CLI can be started
/// read-only. Check its installed option parser, without running it, and
/// bind only the dedicated npm tree of a supported installation.
String? dshBenchmarkModules(String home, String program) {
  if (!Platform.isLinux ||
      !p.isAbsolute(program) ||
      !p.isAbsolute(home) ||
      !File('/usr/bin/node').existsSync()) {
    return null;
  }
  try {
    final executable = File(program);
    final statBinary = executable.statSync();
    if (statBinary.type != FileSystemEntityType.file ||
        statBinary.mode & 0x49 == 0 ||
        statBinary.mode & 0x12 != 0) {
      return null;
    }
    final binary = executable.resolveSymbolicLinksSync();
    const suffix = '/node_modules/@deepseek-ai/dsh/lib/bin.js';
    if (!binary.endsWith(suffix)) return null;
    final root = binary.substring(0, binary.length - suffix.length);
    final direct = p.join(home, '.local/share/dsh');
    final folder = p.dirname(root);
    final versioned =
        RegExp(
          r'^v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.]+)?$',
        ).hasMatch(p.basename(root)) &&
        (File(p.join(folder, '.maprisma')).existsSync() ||
            File(p.join(folder, '.ai-agents-map')).existsSync());
    if (root != direct && !versioned) return null;
    final modules = p.join(root, 'node_modules');
    final parser = File(
      p.join(modules, '@deepseek-ai/dsh-headless/lib/startup.js'),
    );
    final stat = parser.statSync();
    if (stat.type != FileSystemEntityType.file ||
        stat.size > 64 * 1024 ||
        stat.mode & 0x12 != 0 ||
        parser.resolveSymbolicLinksSync() != parser.path) {
      return null;
    }
    final source = parser.readAsStringSync();
    return source.contains('--permission-mode') &&
            source.contains('--approval-policy')
        ? modules
        : null;
  } on FileSystemException {
    return null;
  } on FormatException {
    return null;
  }
}
