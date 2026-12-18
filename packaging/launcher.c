/*
 * DiscogsTool.app/Contents/MacOS/DiscogsTool — the app's executable.
 *
 * It sets up the environment, then runs the bundled Python on one of the
 * project's scripts, chosen by how it was started:
 *
 *   DiscogsTool               the menu-bar app (dt_app), embedded (below)
 *   DiscogsTool --selftest    packaging/selftest.py, the build's check
 *   dt_label, dt_process, …   that tool: the command-line tools are
 *                             symlinks to this file, so argv[0] names it
 *
 * The menu-bar app runs Python *inside this process* rather than exec'ing
 * Resources/python/bin/python3.  macOS takes an app's identity from where
 * its executable lives: an exec'd python3 would show a Dock icon (no
 * LSUIElement), and "Python" with its rocket icon in every alert.
 * sys.executable is still set to the real python3, because dt_server runs
 * `sys.executable dt_label …` and dt_process's multiprocessing spawns it.
 *
 * The tools exec python3, so they behave exactly like `python3 dt_label`.
 *
 * Environment, inherited by everything the app starts:
 *   PATH                        Resources/bin first (ffmpeg, normalize)
 *   DYLD_FALLBACK_LIBRARY_PATH  Frameworks first, where Pillow's Raqm
 *                               finds libfribidi.  dyld reads it at process
 *                               start, so it reaches child processes only,
 *                               which is where labels are drawn.  An ad-hoc
 *                               signed app without the hardened runtime keeps
 *                               DYLD_ variables.
 *   DT_APP_BUNDLE               the .app, for Start at Login and the tools
 *   PYTHONNOUSERSITE            no ~/.local packages shadowing the bundle's
 *   PYTHONDONTWRITEBYTECODE     the bundle is signed; writing into it would
 *                               break the seal.  Bytecode is precompiled.
 * PYTHONHOME, PYTHONPATH and PYTHONSTARTUP are cleared, so a developer's
 * environment can't redirect the bundled Python.
 */

#include <Python.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *TOOLS[] = {"dt_label", "dt_process", "dt_collection", "dt_bpm", NULL};

static void die(const char *what) {
    fprintf(stderr, "DiscogsTool: %s\n", what);
    exit(70);
}

static void join(char *out, const char *a, const char *b) {
    if (snprintf(out, PATH_MAX, "%s/%s", a, b) >= PATH_MAX)
        die("path too long");
}

int main(int argc, char **argv) {
    char raw[PATH_MAX], exe[PATH_MAX];
    uint32_t size = sizeof raw;
    if (_NSGetExecutablePath(raw, &size) != 0 || realpath(raw, exe) == NULL)
        die("can't find its own executable");

    /* exe = <bundle>/Contents/MacOS/DiscogsTool, symlinks resolved */
    char macos[PATH_MAX], contents[PATH_MAX], bundle[PATH_MAX];
    strlcpy(macos, dirname(exe), PATH_MAX);
    strlcpy(contents, dirname(macos), PATH_MAX);
    strlcpy(bundle, dirname(contents), PATH_MAX);

    char resources[PATH_MAX], frameworks[PATH_MAX], home[PATH_MAX], python[PATH_MAX];
    char app[PATH_MAX], bin[PATH_MAX];
    join(resources, contents, "Resources");
    join(frameworks, contents, "Frameworks");
    join(home, resources, "python");
    join(python, home, "bin/python3");
    join(app, resources, "app");
    join(bin, resources, "bin");

    const char *path = getenv("PATH");
    char newpath[8192];
    snprintf(newpath, sizeof newpath, "%s:%s", bin,
             path && *path ? path : "/usr/bin:/bin:/usr/sbin:/sbin");
    char dyld[PATH_MAX * 2];
    snprintf(dyld, sizeof dyld, "%s:/usr/local/lib:/usr/lib", frameworks);

    setenv("PATH", newpath, 1);
    setenv("DYLD_FALLBACK_LIBRARY_PATH", dyld, 1);
    setenv("DT_APP_BUNDLE", bundle, 1);
    setenv("PYTHONNOUSERSITE", "1", 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);
    unsetenv("PYTHONHOME");
    unsetenv("PYTHONPATH");
    unsetenv("PYTHONSTARTUP");

    /* A tool, by the name it was run as, or the self-test: exec python3. */
    char script[PATH_MAX];
    const char *name = basename(argv[0]);
    script[0] = '\0';
    for (const char **t = TOOLS; *t; t++)
        if (strcmp(name, *t) == 0)
            join(script, app, *t);
    int skip = 1;                         /* argv entries consumed */
    if (!script[0] && argc > 1 && strcmp(argv[1], "--selftest") == 0) {
        join(script, app, "packaging/selftest.py");
        skip = 2;
    }
    if (script[0]) {
        char **args = calloc(argc + 2, sizeof *args);
        if (!args) die("out of memory");
        int n = 0;
        args[n++] = python;
        args[n++] = script;
        for (int i = skip; i < argc; i++)
            args[n++] = argv[i];
        execv(python, args);
        perror(python);
        return 127;
    }

    /* The menu-bar app, embedded. */
    char dt_app[PATH_MAX];
    join(dt_app, app, "dt_app");
    PyStatus status;
    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.user_site_directory = 0;
    config.write_bytecode = 0;
    status = PyConfig_SetBytesString(&config, &config.home, home);
    if (PyStatus_Exception(status)) goto fail;
    status = PyConfig_SetBytesString(&config, &config.executable, python);
    if (PyStatus_Exception(status)) goto fail;
    status = PyConfig_SetBytesString(&config, &config.program_name, python);
    if (PyStatus_Exception(status)) goto fail;

    char **args = calloc(argc + 2, sizeof *args);
    if (!args) die("out of memory");
    int n = 0;
    args[n++] = python;
    args[n++] = dt_app;
    for (int i = 1; i < argc; i++)
        args[n++] = argv[i];
    status = PyConfig_SetBytesArgv(&config, n, args);
    if (PyStatus_Exception(status)) goto fail;

    status = Py_InitializeFromConfig(&config);
    if (PyStatus_Exception(status)) goto fail;
    PyConfig_Clear(&config);
    return Py_RunMain();

fail:
    PyConfig_Clear(&config);
    Py_ExitStatusException(status);
}
