#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/pwr_mgt/IOPMLib.h>
#include <libproc.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifndef ECHO_PRIMARY_EXECUTABLE
#define ECHO_PRIMARY_EXECUTABLE ""
#endif

static volatile sig_atomic_t stopping = 0;
static void stop(int sig) {
    (void)sig;
    stopping = 1;
}

static int echo_running(void) {
    int bytes = proc_listpids(PROC_ALL_PIDS, 0, NULL, 0);
    if (bytes <= 0 || bytes > INT_MAX - 4096) return -1;
    int cap = bytes + 4096;
    pid_t *pids = calloc(1, (size_t)cap);
    if (!pids) return -1;
    int got = proc_listpids(PROC_ALL_PIDS, 0, pids, cap);
    if (got < 0) {
        free(pids);
        return -1;
    }
    if (got > cap) got = cap;
    int n = got / (int)sizeof(pid_t);
    int found = 0;
    static const char rel_prefix[] = "/Library/Application Support/EchoRSI/releases/";
    for (int i = 0; i < n; i++) {
        char path[PROC_PIDPATHINFO_MAXSIZE];
        int plen = proc_pidpath(pids[i], path, (uint32_t)sizeof(path));
        if (plen <= 0) continue;
        path[sizeof(path) - 1] = '\0';
        const char *name = strrchr(path, '/');
        if (!name) continue;
        if ((strncmp(path, rel_prefix, sizeof(rel_prefix) - 1) == 0 &&
             (!strcmp(name, "/server") || !strcmp(name, "/discord_agent"))) ||
            (ECHO_PRIMARY_EXECUTABLE[0] != '\0' && !strcmp(path, ECHO_PRIMARY_EXECUTABLE))) {
            found = 1;
            break;
        }
    }
    free(pids);
    return found;
}

int main(void) {
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = stop;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    IOPMAssertionID assertion = kIOPMNullAssertionID;
    while (!stopping) {
        int active = echo_running();
        if (active == 1 && assertion == kIOPMNullAssertionID) {
            IOReturn r = IOPMAssertionCreateWithName(
                kIOPMAssertionTypePreventUserIdleSystemSleep,
                kIOPMAssertionLevelOn,
                CFSTR("Echo services running: keep system awake; allow screen lock and display sleep"),
                &assertion);
            if (r != kIOReturnSuccess) {
                fprintf(stderr, "Echo sleep assertion failed: %x\n", r);
                return 1;
            }
            fprintf(stdout, "Echo active: system sleep prevented; display sleep allowed\n");
            fflush(stdout);
        } else if (active == 0 && assertion != kIOPMNullAssertionID) {
            IOPMAssertionRelease(assertion);
            assertion = kIOPMNullAssertionID;
            fprintf(stdout, "Echo stopped: normal system sleep restored\n");
            fflush(stdout);
        }
        sleep(5);
    }
    if (assertion != kIOPMNullAssertionID) IOPMAssertionRelease(assertion);
    return 0;
}
