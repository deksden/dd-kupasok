#import "ReminderSections.h"
#import <dlfcn.h>

// The private API declarations are kept here. The Swift app uses EventKit for reminder fields.
@interface NSObject (ReminderKitSections)
+ (id)objectIDWithURL:(NSURL *)url;
- (NSUUID *)uuid;
- (id)remObjectID;
- (id)fetchListWithObjectID:(id)objectID error:(NSError **)error;
- (id)fetchReminderWithObjectID:(id)objectID error:(NSError **)error;
- (NSArray *)fetchListSectionsWithListObjectID:(id)objectID error:(NSError **)error;
- (id)list;
- (id)parentReminder;
- (id)subtaskContext;
- (BOOL)hasSubtasksWithError:(NSError **)error;
- (id)flaggedContext;
- (NSInteger)flagged;
- (id)attachmentContext;
- (NSArray *)attachments;
- (id)assignmentContext;
- (NSArray *)assignments;
- (id)hashtagContext;
- (NSArray *)hashtags;
- (id)urgentAlarmContext;
- (BOOL)isUrgentStateEnabledForCurrentUser;
- (id)title;
- (NSString *)displayName;
- (id)initWithStore:(id)store;
- (id)updateList:(id)list;
- (id)sectionsContextChangeItem;
- (id)addListSectionWithDisplayName:(NSString *)name toListSectionContextChangeItem:(id)context;
- (void)setUnsavedSectionIDsOrdering:(NSArray *)ordering;
- (void)setShouldUpdateSectionsOrdering:(BOOL)update;
- (id)initWithMemberIdentifier:(NSUUID *)member groupIdentifier:(NSUUID *)group
                    isObsolete:(BOOL)obsolete modifiedOn:(NSDate *)date;
- (id)initWithMemberships:(NSArray *)memberships;
- (void)setUnsavedMembershipsOfRemindersInSections:(id)memberships;
- (BOOL)saveSynchronouslyWithError:(NSError **)error;
@end

static id objectID(NSString *identifier, NSString *entity) {
    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:identifier.lastPathComponent];
    if (!uuid) return nil;
    NSURL *url = [NSURL URLWithString:[NSString stringWithFormat:@"x-apple-reminderkit://%@/%@", entity, uuid.UUIDString]];
    return [NSClassFromString(@"REMObjectID") objectIDWithURL:url];
}

static BOOL loadReminderKit(void) {
    static void *framework;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        framework = dlopen("/System/Library/PrivateFrameworks/ReminderKit.framework/ReminderKit", RTLD_NOW | RTLD_LOCAL);
    });
    return framework != NULL;
}

static NSDictionary *placeReminders(NSString *listID, NSArray<NSString *> *sectionNames,
                                    NSDictionary<NSString *, NSArray<NSString *> *> *placements,
                                    NSDictionary<NSString *, NSString *> *previousSections) {
    if (!loadReminderKit()) return nil;
    id requestedList = objectID(listID, @"REMCDList");
    if (!requestedList) return nil;
    id store = [NSClassFromString(@"REMStore") new];
    id list = [store fetchListWithObjectID:requestedList error:nil];
    if (!list || ![[list remObjectID] isEqual:requestedList]) return nil;
    NSArray *sections = [store fetchListSectionsWithListObjectID:requestedList error:nil];
    if (!sections) return nil;

    NSMutableDictionary *byName = [NSMutableDictionary dictionary];
    NSMutableArray *sectionOrder = [NSMutableArray array];
    for (id section in sections) {
        NSString *name = [section displayName];
        id identifier = [section remObjectID];
        if (!name || !identifier) return nil;
        [sectionOrder addObject:identifier];
        // Check for ambiguity before writing. Users can create sections with the same title.
        byName[name] = byName[name] ? NSNull.null : identifier;
    }

    NSMutableDictionary<NSString *, NSString *> *result = [NSMutableDictionary dictionary];
    NSMutableDictionary<NSString *, NSMutableDictionary<NSString *, NSUUID *> *> *moves = [NSMutableDictionary dictionary];
    for (NSString *identifier in placements) {
        NSArray<NSString *> *placement = placements[identifier];
        NSString *name = placement[1];
        id currentSection = byName[name];
        if (currentSection == NSNull.null) continue;
        NSString *expectedSection = [[currentSection uuid] UUIDString];
        if (expectedSection && [expectedSection isEqualToString:previousSections[identifier]]) {
            result[identifier] = expectedSection;
            continue;
        }
        id reminderID = objectID(identifier, @"REMCDReminder");
        if (!reminderID) continue;
        id reminder = [store fetchReminderWithObjectID:reminderID error:nil];
        id title = [reminder title];
        if ([title isKindOfClass:NSAttributedString.class]) title = [(NSAttributedString *)title string];
        if (!reminder || ![[[reminder list] remObjectID] isEqual:requestedList] ||
            [reminder parentReminder] || ![title isEqual:placement[0]]) continue;
        if (!moves[name]) moves[name] = [NSMutableDictionary dictionary];
        moves[name][identifier] = [reminderID uuid];
    }
    if (!moves.count) return result;

    id save = [[NSClassFromString(@"REMSaveRequest") alloc] initWithStore:store];
    id context = [[save updateList:list] sectionsContextChangeItem];
    if (!context) return nil;
    NSMutableArray *memberships = [NSMutableArray array];
    BOOL created = NO;
    NSDate *now = [NSDate date];
    for (NSString *name in sectionNames) {
        if (!moves[name]) continue;
        id sectionID = byName[name];
        if (!sectionID) {
            id change = [save addListSectionWithDisplayName:name toListSectionContextChangeItem:context];
            sectionID = [change remObjectID];
            if (!sectionID) return nil;
            [sectionOrder addObject:sectionID];
            created = YES;
        }
        NSUUID *sectionUUID = [sectionID uuid];
        if (!sectionUUID) return nil;
        for (NSString *identifier in moves[name]) {
            id change = [[NSClassFromString(@"REMMembership") alloc]
                initWithMemberIdentifier:moves[name][identifier] groupIdentifier:sectionUUID
                isObsolete:NO modifiedOn:now];
            if (!change) return nil;
            [memberships addObject:change];
            result[identifier] = sectionUUID.UUIDString;
        }
    }
    if (created) {
        [context setUnsavedSectionIDsOrdering:sectionOrder];
        [context setShouldUpdateSectionsOrdering:YES];
    }
    id changes = [[NSClassFromString(@"REMMemberships") alloc] initWithMemberships:memberships];
    if (!changes || !memberships.count) return nil;
    [context setUnsavedMembershipsOfRemindersInSections:changes];
    return [save saveSynchronouslyWithError:nil] ? result : nil;
}

NSDictionary<NSString *, NSString *> *KupasokPlaceReminders(
    NSString *listID, NSArray<NSString *> *sectionNames,
    NSDictionary<NSString *, NSArray<NSString *> *> *placements,
    NSDictionary<NSString *, NSString *> *previousSections) {
    @try {
        return placeReminders(listID, sectionNames, placements, previousSections);
    } @catch (NSException *exception) {
        return nil;
    }
}

NSSet<NSString *> *KupasokPlainReminderIDs(NSString *listID, NSArray<NSString *> *identifiers) {
    @try {
        if (!loadReminderKit()) return [NSSet set];
        id requestedList = objectID(listID, @"REMCDList");
        if (!requestedList) return [NSSet set];
        id store = [NSClassFromString(@"REMStore") new];
        NSMutableSet *plain = [NSMutableSet set];
        for (NSString *identifier in identifiers) {
            id reminderID = objectID(identifier, @"REMCDReminder");
            if (!reminderID) continue;
            id reminder = [store fetchReminderWithObjectID:reminderID error:nil];
            if (!reminder || ![[[reminder list] remObjectID] isEqual:requestedList] || [reminder parentReminder]) {
                continue;
            }
            id subtasks = [reminder subtaskContext];
            id flagged = [reminder flaggedContext];
            NSError *error = nil;
            if (!subtasks || !flagged || [subtasks hasSubtasksWithError:&error] || error || [flagged flagged] != 0 ||
                [[reminder attachmentContext] attachments].count || [[reminder assignmentContext] assignments].count ||
                [[reminder hashtagContext] hashtags].count || [[reminder urgentAlarmContext] isUrgentStateEnabledForCurrentUser]) {
                continue;
            }
            [plain addObject:identifier];
        }
        return plain;
    } @catch (NSException *exception) {
        return [NSSet set];
    }
}
