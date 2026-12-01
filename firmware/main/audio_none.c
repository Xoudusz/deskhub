// Boards without a speaker codec (the S3 4.3B, the simulator): sounds are no-ops.
// No microphone either; the simulator still reports one so it shows the mic button.
#include "audio.h"

void audio_init(void) {}
bool audio_available(void) { return false; }
void audio_set_volume(int volume) { (void)volume; }
void audio_play(sound_t s) { (void)s; }

#ifdef HUB_SIM
bool audio_mic_available(void) { return true; }
#else
bool audio_mic_available(void) { return false; }
#endif
bool audio_rec_start(void) { return false; }
void audio_rec_stop(void) {}
void audio_rec_abort(void) {}
bool audio_rec_active(void) { return false; }
bool audio_rec_finished(void) { return false; }
int audio_rec_level(void) { return 0; }
const int16_t *audio_rec_take(size_t *samples)
{
    if (samples) *samples = 0;
    return NULL;
}
