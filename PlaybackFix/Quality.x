#import <Foundation/Foundation.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <string.h>

// Adapt PoomSmart/YTClassicVideoQuality@794abcc to the embedded YTLite.
// Only borrow the classic controller for the synchronous formats callback.
// Never cache a video's scope across playback sessions or threads.
static _Thread_local __unsafe_unretained id currentClassic;

static id objectField(id owner, const char *name) {
    if (!owner) return nil;
    Ivar field = class_getInstanceVariable(object_getClass(owner), name);
    const char *type = field ? ivar_getTypeEncoding(field) : NULL;
    return type && type[0] == '@' ? object_getIvar(owner, field) : nil;
}

@protocol QualityParent
- (id)parentResponder;
@end

%group ClassicContext
%hook YTVideoQualitySwitchOriginalController
- (void)setUserSelectableFormats:(NSArray *)formats {
    id previous = currentClassic;
    currentClassic = self;
    @try {
        %orig;
    } @finally {
        currentClassic = previous;
    }
}
%end
%end

static BOOL fromYTLite(void *caller) {
    Dl_info image;
    if (!dladdr(caller, &image) || !image.dli_fname) return NO;
    const char *base = strrchr(image.dli_fname, '/');
    return strcmp(base ? base + 1 : image.dli_fname, "YTLite.dylib") == 0;
}

%group RedesignedGuard
%hook YTVideoQualitySwitchRedesignedController
- (id)initWithServiceRegistryScope:(id)scope parentResponder:(id)parent {
    // Preserve native calls and already-corrected tweaks. If injection order
    // puts YTLite outside our formats hook, identify its direct caller instead.
    if (scope || parent) return %orig;
    id classic = currentClassic;
    if (!classic && !fromYTLite(__builtin_return_address(0))) return %orig;

    id video = objectField(classic, "_video");
    id activeScope = objectField(video, "_serviceRegistryScope");
    if (!activeScope) return nil;
    id responder = [classic respondsToSelector:@selector(parentResponder)]
        ? [(id<QualityParent>)classic parentResponder] : nil;
    return %orig(activeScope, responder);
}
%end
%end

%ctor {
    Class redesigned = objc_getClass("YTVideoQualitySwitchRedesignedController");
    Class classic = objc_getClass("YTVideoQualitySwitchOriginalController");
    if (class_getInstanceMethod(redesigned, @selector(initWithServiceRegistryScope:parentResponder:))) {
        if (class_getInstanceMethod(classic, @selector(setUserSelectableFormats:))) {
            %init(ClassicContext);
        }
        %init(RedesignedGuard);
    }
}
