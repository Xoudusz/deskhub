#pragma once

#include <stdbool.h>
#include <stddef.h>

// Web socket server at ws://<host>/ws that the PC companion connects to.
void hub_server_start(void);

// True while an authenticated companion has sent something in the last few seconds.
bool hub_server_pc_online(void);

// Queue a JSON text frame for the companion. Safe from any task.
void hub_server_send(const char *json);

// Queue a binary frame: the 4-byte magic, then len bytes of data (copied). Safe from any
// task. False when no companion is connected or there is no memory for the copy.
bool hub_server_send_binary(const char magic[4], const void *data, size_t len);
