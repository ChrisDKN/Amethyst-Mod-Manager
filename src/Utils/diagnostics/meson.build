py.install_sources(
  '__init__.py',
  'conflicts.py',
  'crash_reports.py',
  'expected.py',
  'performance.py',
  'privacy.py',
  'report_logs.py',
  'session_log.py',
  'stderr.py',
  'system.py',
  'watchdog.py',
  subdir: 'Utils/diagnostics',
)

if host_machine.system() == 'linux' and py.language_version().version_compare('<3.14')
  unwind = dependency('libunwind', version: '>=1.8', required: false)
  if unwind.found() and add_languages('c', native: false, required: false)
    python_dev = py.dependency(required: false)
    if python_dev.found()
      py.extension_module(
        '_native_crash',
        'native_crash.c',
        dependencies: [python_dev, unwind],
        install: true,
        subdir: 'Utils/diagnostics',
      )
    endif
  endif
endif
