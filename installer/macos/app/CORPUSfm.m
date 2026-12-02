// CORPUSfm.app's main program: registers the daemons sealed in this bundle through SMAppService.
// macOS attributes them to this app, so its background-activity notice and approval name CORPUSfm.
//
//   CORPUSfm status|register|unregister [label...]   one "<label> <state>" line each (default: all)
//   CORPUSfm open-settings                           the pane where an administrator approves them
//   CORPUSfm                                         (opened in Finder) the same pane
//
// It starts nothing by itself and holds no privilege: approval is macOS's and the administrator's.
#import <AppKit/AppKit.h>
#import <ServiceManagement/ServiceManagement.h>

static NSArray<NSString *> *Labels(void) {
    return @[@"com.corpusfm.tmpfiles", @"com.corpusfm.web", @"com.corpusfm.update"];
}

static NSString *StateName(SMAppServiceStatus status) {
    switch (status) {
        case SMAppServiceStatusNotRegistered: return @"not-registered";
        case SMAppServiceStatusEnabled: return @"enabled";
        case SMAppServiceStatusRequiresApproval: return @"requires-approval";
        case SMAppServiceStatusNotFound: return @"not-found";
    }
    return @"unknown";
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *verb = argc > 1 ? @(argv[1]) : @"open-settings";
        if ([verb isEqualToString:@"open-settings"] || [verb hasPrefix:@"-"]) {
            [SMAppService openSystemSettingsLoginItems];
            return 0;
        }
        BOOL doRegister = [verb isEqualToString:@"register"];
        BOOL doUnregister = [verb isEqualToString:@"unregister"];
        if (!doRegister && !doUnregister && ![verb isEqualToString:@"status"]) {
            fprintf(stderr, "usage: CORPUSfm status|register|unregister [label...] | open-settings\n");
            return 64;
        }
        NSMutableArray<NSString *> *labels = [NSMutableArray array];
        for (int i = 2; i < argc; i++) {
            if (![Labels() containsObject:@(argv[i])]) {
                fprintf(stderr, "CORPUSfm: no daemon labelled %s in this app\n", argv[i]);
                return 64;
            }
            [labels addObject:@(argv[i])];
        }
        int rc = 0;
        for (NSString *label in labels.count ? labels : Labels()) {
            SMAppService *service =
                [SMAppService daemonServiceWithPlistName:[label stringByAppendingString:@".plist"]];
            NSError *error = nil;
            BOOL ok = YES;
            if (doRegister) ok = [service registerAndReturnError:&error];
            if (doUnregister && service.status != SMAppServiceStatusNotRegistered)
                ok = [service unregisterAndReturnError:&error];
            SMAppServiceStatus status = service.status;
            // Waiting for the administrator is an ordinary answer, and macOS may report it as an error.
            if (!ok && !(doRegister && (status == SMAppServiceStatusRequiresApproval
                                        || status == SMAppServiceStatusEnabled))) {
                fprintf(stderr, "CORPUSfm: %s %s: %s (%s %ld)\n", verb.UTF8String, label.UTF8String,
                        error.localizedDescription.UTF8String, error.domain.UTF8String, (long)error.code);
                rc = 1;
            }
            printf("%s %s\n", label.UTF8String, StateName(status).UTF8String);
        }
        return rc;
    }
}
