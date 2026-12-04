#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

// Returns the native section ID for each eligible reminder that has been placed.
NSDictionary<NSString *, NSString *> * _Nullable KupasokPlaceReminders(
    NSString *listID, NSArray<NSString *> *sectionNames,
    NSDictionary<NSString *, NSArray<NSString *> *> *placements,
    NSDictionary<NSString *, NSString *> *previousSections);

NS_ASSUME_NONNULL_END
