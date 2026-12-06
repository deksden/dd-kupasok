#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

// Returns the native section ID for each eligible reminder that has been placed.
NSDictionary<NSString *, NSString *> * _Nullable KupasokPlaceReminders(
    NSString *listID, NSArray<NSString *> *sectionNames,
    NSDictionary<NSString *, NSArray<NSString *> *> *placements,
    NSDictionary<NSString *, NSString *> *previousSections);

// Only returns IDs of records known to have no native metadata that EventKit omits.
NSSet<NSString *> *KupasokPlainReminderIDs(NSString *listID, NSArray<NSString *> *identifiers);

NS_ASSUME_NONNULL_END
