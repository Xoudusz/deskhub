// Boards without the wake word (the S3 4.3B): no speech models, no listening.
#include <stdbool.h>

#include "wake.h"

void wake_init(void) {}
bool wake_available(void) { return false; }
void wake_set_enabled(bool on) { (void)on; }
bool wake_enabled(void) { return false; }
void wake_announce(void) {}
