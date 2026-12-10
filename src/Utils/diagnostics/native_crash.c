#define _GNU_SOURCE
#define PY_SSIZE_T_CLEAN
#define UNW_LOCAL_ONLY
#include <Python.h>
#include <errno.h>
#include <limits.h>
#include <libunwind.h>
#include <signal.h>
#include <string.h>
#include <unistd.h>

static struct sigaction previous_segv;
static volatile sig_atomic_t crash_fd = -1;

static void write_frame(unw_cursor_t *cursor)
{
    char path[PATH_MAX];
    unw_word_t offset;
    if (unw_get_elf_filename(cursor, path, sizeof(path), &offset) < 0)
        return;

    const char *slash = strrchr(path, '/');
    const char *module = slash ? slash + 1 : path;
    size_t length = strlen(module);
    if (length == 0 || length > 128)
        return;
    for (size_t i = 0; i < length; i++) {
        char c = module[i];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '_' || c == '.' ||
              c == '+' || c == '-'))
            return;
    }

    char line[sizeof("Native frame:  +0x\n") + 128 + 2 * sizeof(offset)] = "Native frame: ";
    char *end = line + sizeof("Native frame: ") - 1;
    memcpy(end, module, length);
    end += length;
    memcpy(end, " +0x", 4);
    end += 4;

    char digits[2 * sizeof(offset)];
    size_t count = 0;
    do {
        digits[count++] = "0123456789abcdef"[offset & 0xf];
        offset >>= 4;
    } while (offset);
    while (count)
        *end++ = digits[--count];
    *end++ = '\n';
    (void)write(crash_fd, line, (size_t)(end - line));
}

static void capture_segv(int signum, siginfo_t *info, void *context)
{
    (void)info;
    int saved_errno = errno;
    // Let faulthandler handle the original signal even if unwinding faults.
    if (sigaction(signum, &previous_segv, NULL) < 0)
        _exit(128 + signum);

    unw_cursor_t cursor;
    if (unw_init_local2(&cursor, context, UNW_INIT_SIGNAL_FRAME) == 0) {
        for (int frame = 0; frame < 25; frame++) {
            write_frame(&cursor);
            if (unw_step(&cursor) <= 0)
                break;
        }
    }

    errno = saved_errno;
    raise(signum);
}

static PyObject *install(PyObject *module, PyObject *arg)
{
    (void)module;
    long fd = PyLong_AsLong(arg);
    if (PyErr_Occurred())
        return NULL;
    if (fd < 0 || fd > INT_MAX) {
        PyErr_SetString(PyExc_ValueError, "Invalid crash log file descriptor");
        return NULL;
    }
    if (crash_fd >= 0)
        Py_RETURN_NONE;

    struct sigaction action = {0};
    action.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_NODEFER;
    action.sa_sigaction = capture_segv;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGSEGV, NULL, &previous_segv) < 0)
        return PyErr_SetFromErrno(PyExc_OSError);

    crash_fd = (int)fd;
    if (sigaction(SIGSEGV, &action, NULL) < 0) {
        crash_fd = -1;
        return PyErr_SetFromErrno(PyExc_OSError);
    }
    Py_RETURN_NONE;
}

static PyMethodDef methods[] = {
    {"install", install, METH_O, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef definition = {
    PyModuleDef_HEAD_INIT,
    .m_name = "_native_crash",
    .m_size = -1,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__native_crash(void)
{
    return PyModule_Create(&definition);
}
