// The program of one CORPUSfm LaunchDaemon, compiled once per role (-DCFM_WEB, -DCFM_UPDATE,
// -DCFM_TMPFILES). launchd has already applied the sealed definition's account. This finds the
// installation through its published locator and becomes the fixed command of that role: it takes no
// argument, reads no other input and stays in no process tree.
//
// The locator and, for the two root roles, the program itself must be root's alone, together with the
// directories the installer created around them: a root daemon may not run what the service account
// could have replaced.
#import <Foundation/Foundation.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef CFM_LOCATOR
#define CFM_LOCATOR "/private/etc/corpusfm/locator.json"
#endif
#ifndef CFM_OWNER
#define CFM_OWNER 0
#endif

static int Refuse(NSString *why) {
    fprintf(stderr, "CORPUSfm launcher: %s\n", why.UTF8String);
    return 78;  // EX_CONFIG
}

// Root-owned, not a link and not group- or world-writable: `path` and the directories just above it.
static BOOL Trusted(NSString *path, int levels) {
    for (NSString *p = path; levels > 0; levels--, p = p.stringByDeletingLastPathComponent) {
        struct stat st;
        if (lstat(p.fileSystemRepresentation, &st) != 0 || S_ISLNK(st.st_mode)
            || st.st_uid != CFM_OWNER || (st.st_mode & 022)) return NO;
    }
    return YES;
}

int main(void) {
    @autoreleasepool {
        NSString *locator = @CFM_LOCATOR;
        if (!Trusted(locator, 2)) return Refuse(@"the installation locator is absent or not root's alone");
        NSData *data = [NSData dataWithContentsOfFile:locator];
        id record = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
        NSString *root = [record isKindOfClass:NSDictionary.class] ? record[@"install_dir"] : nil;
        if (![root isKindOfClass:NSString.class] || !root.isAbsolutePath || root.length < 2
            || [root.pathComponents containsObject:@".."])
            return Refuse(@"the installation locator names no usable install directory");
        if (chdir(root.fileSystemRepresentation) != 0) return Refuse(@"the install directory is not there");
#if defined(CFM_WEB)
        NSString *python = [root stringByAppendingPathComponent:@"venv/bin/python"];
        const char *path = python.fileSystemRepresentation;
        execl(path, path, "-m", "corpusfm.app.web", (char *)NULL);
#else
#if defined(CFM_UPDATE)
        NSString *script = [root stringByAppendingPathComponent:@"bin/corpusfm-update"];
#elif defined(CFM_TMPFILES)
        NSString *script = [root stringByAppendingPathComponent:@"bin/cfm-tmpfiles"];
#else
#error a role is required
#endif
        if (!Trusted(script, 3)) return Refuse([script stringByAppendingString:@" is absent or not root's alone"]);
        const char *path = script.fileSystemRepresentation;
#if defined(CFM_UPDATE)
        execl(path, path, (char *)NULL);
#else
        execl("/bin/sh", "/bin/sh", path, (char *)NULL);
#endif
#endif
        return Refuse([NSString stringWithFormat:@"could not start %s: %s", path, strerror(errno)]);
    }
}
