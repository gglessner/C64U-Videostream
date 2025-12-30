# Ultimate 64 REST API Temp File Leak Bug Analysis

**Date:** December 30, 2024  
**Affected Firmware:** Ultimate 64 / Ultimate II+ (all versions with REST API)  
**Severity:** High (Systemic)  
**Repository:** https://github.com/GideonZ/1541ultimate

---

## Executive Summary

The Ultimate 64 REST API contains a **systemic bug** affecting **ALL POST endpoints** that causes the API to stop responding after approximately **323 POST requests**. This occurs because:

1. **Temporary files** created during POST request handling are **never deleted** from the RAM disk
2. **TempfileWriter objects** are never freed (memory leak)
3. **REUWriter objects** are also never freed (additional memory leak)

The bug affects every API endpoint that accepts file uploads or binary data via POST.

---

## Affected API Endpoints

### Endpoints Using TempfileWriter (Temp File + Memory Leak)

| Endpoint | Purpose | File | Line |
|----------|---------|------|------|
| `POST /v1/machine:writemem` | Write binary data to C64 memory | `route_machine.cc` | 125 |
| `POST /v1/runners:sidplay` | Play SID music files | `route_runners.cc` | 24 |
| `POST /v1/runners:load_prg` | Load PRG programs | `route_runners.cc` | 60 |
| `POST /v1/runners:run_prg` | Run PRG programs | `route_runners.cc` | 68 |
| `POST /v1/runners:run_crt` | Run cartridge images | `route_runners.cc` | 91 |
| `POST /v1/drives:mount` | Mount disk images | `route_drives.cc` | 78 |
| `POST /v1/drives:load_rom` | Load drive ROMs | `route_drives.cc` | 149 |
| `POST /v1/configs` | Update configuration via JSON | `route_configs.cc` | 251 |

### Endpoints Using REUWriter (Memory Leak Only)

| Endpoint | Purpose | File | Line |
|----------|---------|------|------|
| `POST /v1/runners:modplay` | Play MOD music files | `route_runners.cc` | 125 |

---

## Bug Description

When using any REST API POST method that accepts binary data or file uploads, the firmware:

1. Creates a temporary file in `/Temp/` (a FAT-formatted RAM disk)
2. Writes the uploaded binary data to this temp file
3. Reads the data back to perform the requested operation
4. **Fails to delete the temporary file after the operation completes**
5. **Fails to free the TempfileWriter object (memory leak)**

After approximately 300-400 POST requests, the `/Temp/` RAM disk becomes full, and subsequent API calls fail with:

```json
{
  "errors": ["Could not read data from attachment"]
}
```

HTTP Status: `404 Not Found`

---

## Impact

### Affected Use Cases

| Use Case | API Calls Made | Will Hit Limit? |
|----------|----------------|-----------------|
| Video streaming to C64 | Each frame = 1 POST | **Yes, within seconds** |
| Playing multiple SID files | Each SID = 1 POST | Yes, ~323 songs |
| Mounting multiple disk images | Each mount = 1 POST | Yes, ~323 disks |
| Loading/running programs | Each program = 1 POST | Yes, ~323 programs |
| Automated testing | Multiple POSTs | Yes, quickly |
| Bulk configuration changes | Each config = 1 POST | Yes, if automated |

### Symptoms

- API stops accepting POST requests after ~323 operations
- Error message: "Could not read data from attachment"
- The C64 itself continues to function normally
- `machine:reset` and `machine:reboot` do NOT clear the issue
- **Only a physical power cycle restores API functionality**

---

## Root Cause Analysis

### Issue 1: TempfileWriter Never Deleted

**File:** `software/api/routes.cc`  
**Function:** `writer_complete()` (Lines 20-33)

The callback function invoked after a POST request body has been processed calls the appropriate API handler but **never deletes the TempfileWriter object**:

```cpp
// Lines 20-33 of software/api/routes.cc
void writer_complete(TempfileWriter *writer, const void *context1, void *context2)
{
    const ApiCall_t *func = (const ApiCall_t *)context1;
    ArgsURI *args = (ArgsURI *)context2;
    if (func) {
        ResponseWrapper respw(writer->get_response());
        if (args->Validate(*func, &respw) != 0) {
            respw.json_response(HTTP_BAD_REQUEST);
        } else {
            func->proc(*args, writer->get_request(), &respw, writer);
        }
        delete args;  // ← args is deleted
    }
    // BUG: 'writer' is NEVER deleted!
    // The TempfileWriter object and its temp files persist forever
}
```

### Issue 2: Temp Files Never Deleted from Filesystem

**File:** `software/api/attachment_writer.h`  
**Function:** `~TempfileWriter()` (Lines 53-62)

Even if the `TempfileWriter` were properly deleted, its destructor does NOT remove the temporary files from the filesystem:

```cpp
// Lines 53-62 of software/api/attachment_writer.h
~TempfileWriter()
{
    // filenames were created with strdup, so we need to free them here
    for (int i=0; i<filenames.get_elements(); i++) {
        free((char *)filenames[i]);  // ← Only frees the STRING pointer, NOT the file!
    }
    for (int i=0; i<filebuffers.get_elements(); i++) {
        free(filebuffers[i]);
    }
    // BUG: No f_unlink() or FileManager::delete_file() call!
    // The actual temp files on disk are NEVER deleted!
}
```

### Issue 3: REUWriter Never Deleted

**File:** `software/api/attachment_reu.h`  
**Function:** `collect()` case `eTerminate` (Lines 75-88)

The REUWriter callback also fails to delete itself after completing:

```cpp
// Lines 75-88 of software/api/attachment_reu.h
case eTerminate:
    printf("Uploaded data to REU has size %d:\n", (int)file_size);

    // The actual function should now be called to do something with these files
    if (func) {
        ResponseWrapper respw(resp);
        if (args->Validate(*func, &respw) != 0) {
            respw.json_response(HTTP_BAD_REQUEST);
        } else {
            func->proc(*args, req, &respw, this);
        }
        delete args;  // ← args is deleted
    }
    // BUG: 'this' (REUWriter) is NEVER deleted!
    break;
```

### Temp File Creation

Temp files are created in the `collect()` method with incrementing names:

**File:** `software/api/attachment_writer.h`  
**Lines:** 92-94, 103

```cpp
case eDataStart:
    sprintf(filename, TEMP_FILE_PATH "temp%04x", temp_count++);
    filenames.append(strdup(filename));
```

This creates files named `/Temp/temp0000`, `/Temp/temp0001`, `/Temp/temp0002`, etc.

The `temp_count` is a static variable (defined in `routes.cc` line 44) that increments forever, but since old files are never deleted, the filesystem fills up long before the counter wraps.

---

## Technical Details

### RAM Disk Configuration

The `/Temp/` directory is backed by a RAM disk defined in the linker scripts:

**File:** `target/u64/riscv/ultimate/linker.x` (Lines 270-271)
```
PROVIDE( __ram_disk_start = 0x2000000 );   // 32 MB
PROVIDE( __ram_disk_limit = 0x3000000 );   // 48 MB
// Size = 16 MB (0x1000000 = 16,777,216 bytes)
```

### RAM Disk Initialization

**File:** `software/filesystem/ramdisk.cc` (Lines 16-41)

```cpp
void init_ram_disk(void *obj, void *param)
{
    const int sz = 512;
    const int size = (int)&__ram_disk_limit - (int)&__ram_disk_start;
    const int sectors = size / sz;
    ramdisk_blk = new BlockDevice_Ram(&__ram_disk_start, sz, sectors);
    
    // Format as FAT filesystem
    FileSystem *ramdisk_fs;
    Partition *ramdisk_prt;
    ramdisk_prt = new Partition(ramdisk_blk, 0, 0, 0);
    ramdisk_fs  = new FileSystemFAT(ramdisk_prt);
    ramdisk_fs->format("RamDisk");
    delete ramdisk_fs;
    delete ramdisk_prt;
    
    // Mount at /Temp/
    ramdisk_node = new FileDevice(ramdisk_blk, "Temp", "RAM Disk");
    ramdisk_node->attach_disk(512);
    FileManager::getFileManager()->add_root_entry(ramdisk_node);
}
```

### Why ~323 Operations?

The FAT filesystem formatted on a 16 MB RAM disk has limitations:

1. **FAT12/FAT16 Root Directory Limit**: FAT12/16 filesystems have a fixed-size root directory with a limited number of entries (typically 224-512 entries depending on configuration)

2. **File Overhead**: Each temp file, regardless of content size, consumes:
   - One or more directory entries (32 bytes each)
   - At least one cluster for data
   - FAT table entries

3. **Calculation**: With typical settings:
   - ~512 root directory entries maximum
   - Minus overhead for volume label, etc.
   - Minus some entries consumed by the FAT filesystem itself
   - Results in approximately 300-400 usable file slots

4. **Variable Payload Size**: Larger POST payloads consume more clusters, but the directory entry limit is typically hit first

---

## Reproduction Steps

1. Connect to Ultimate 64 REST API
2. Freeze the C64: `PUT /v1/machine:pause`
3. Execute the following in a loop:

```python
import requests

ULTIMATE64_IP = "10.0.0.53"  # Replace with your IP

# Pause the machine first
requests.put(f"http://{ULTIMATE64_IP}/v1/machine:pause")

for i in range(400):
    data = bytes([0x00] * 8192)  # 8KB of zeros
    response = requests.post(
        f"http://{ULTIMATE64_IP}/v1/machine:writemem?address=2000",
        data=data,
        headers={"Content-Type": "application/octet-stream"}
    )
    print(f"Request {i}: {response.status_code}")
    if response.status_code != 200:
        print(f"Failed at request {i}: {response.text}")
        break

# Resume the machine
requests.put(f"http://{ULTIMATE64_IP}/v1/machine:resume")
```

4. Observe failure around request 323 with error "Could not read data from attachment"

---

## Proposed Fixes

### Fix 1: Delete TempfileWriter in `writer_complete()`

**File:** `software/api/routes.cc`  
**Location:** End of `writer_complete()` function, after line 32

```cpp
void writer_complete(TempfileWriter *writer, const void *context1, void *context2)
{
    const ApiCall_t *func = (const ApiCall_t *)context1;
    ArgsURI *args = (ArgsURI *)context2;
    if (func) {
        ResponseWrapper respw(writer->get_response());
        if (args->Validate(*func, &respw) != 0) {
            respw.json_response(HTTP_BAD_REQUEST);
        } else {
            func->proc(*args, writer->get_request(), &respw, writer);
        }
        delete args;
    }
    delete writer;  // ← ADD THIS LINE
}
```

### Fix 2: Delete temp files in `~TempfileWriter()` destructor

**File:** `software/api/attachment_writer.h`  
**Location:** Replace the destructor (lines 53-62)

```cpp
~TempfileWriter()
{
    // DELETE THE ACTUAL TEMP FILES FIRST
    for (int i=0; i<filenames.get_elements(); i++) {
#ifdef USE_FILEMANAGER
        FileManager::getFileManager()->delete_file(filenames[i]);
#else
        unlink(filenames[i]);
#endif
        free((char *)filenames[i]);
    }
    for (int i=0; i<filebuffers.get_elements(); i++) {
        free(filebuffers[i]);
    }
}
```

### Fix 3: Delete REUWriter in `collect()` eTerminate case

**File:** `software/api/attachment_reu.h`  
**Location:** End of `case eTerminate:` block, before the `break;` (after line 87)

```cpp
case eTerminate:
    printf("Uploaded data to REU has size %d:\n", (int)file_size);

    if (func) {
        ResponseWrapper respw(resp);
        if (args->Validate(*func, &respw) != 0) {
            respw.json_response(HTTP_BAD_REQUEST);
        } else {
            func->proc(*args, req, &respw, this);
        }
        delete args;
    }
    delete this;  // ← ADD THIS LINE (or handle via caller)
    break;
```

**Note:** `delete this;` is valid C++ but unconventional. An alternative is to modify the callback architecture to return the writer object for the caller to delete.

---

## Summary of Required Changes

| File | Line(s) | Change Required |
|------|---------|-----------------|
| `software/api/routes.cc` | After line 32 | Add `delete writer;` |
| `software/api/attachment_writer.h` | Lines 53-62 | Add file deletion before freeing filename strings |
| `software/api/attachment_reu.h` | After line 87 | Add `delete this;` or restructure callback |

---

## Alternative Fix: Use In-Memory Buffers Instead of Temp Files

For small payloads (which most API calls are), consider storing the data directly in memory instead of writing to the filesystem. This would:
- Eliminate filesystem overhead
- Improve performance
- Avoid the need for cleanup

This would require more significant refactoring of the `TempfileWriter` class.

---

## Workarounds (Until Firmware is Patched)

### 1. Power Cycle the Ultimate 64
The only way to clear the accumulated temp files is a full power cycle. `machine:reset` and `machine:reboot` do NOT clear the RAM disk.

### 2. Limit API Calls
Keep POST requests under ~300 operations per power cycle. For video streaming applications, this severely limits playback time.

### 3. Use PUT Method When Possible
The `PUT` method with hex-encoded data in the URL (limited to 128 bytes) does NOT use temp files:
```
PUT /v1/machine:writemem?address=2000&data=A9008D0DD0...
```
This approach has a 128-byte limit but doesn't accumulate temp files.

### 4. Batch Operations
Combine multiple small writes into single larger writes to reduce the number of temp files created.

---

## Complete File Reference

### Files Containing Bugs

| File | Bug Type | Lines |
|------|----------|-------|
| `software/api/routes.cc` | Missing `delete writer;` | 20-33 |
| `software/api/attachment_writer.h` | Missing file deletion in destructor | 53-62 |
| `software/api/attachment_reu.h` | Missing `delete this;` | 75-88 |

### Files Defining Affected API Endpoints

| File | Endpoints Defined |
|------|-------------------|
| `software/api/route_machine.cc` | `machine:writemem` (line 125) |
| `software/api/route_runners.cc` | `runners:sidplay` (24), `runners:load_prg` (60), `runners:run_prg` (68), `runners:run_crt` (91), `runners:modplay` (125) |
| `software/api/route_drives.cc` | `drives:mount` (78), `drives:load_rom` (149) |
| `software/api/route_configs.cc` | `configs` (251) |

### Related Infrastructure Files

| File | Purpose |
|------|---------|
| `software/api/routes.cc` | Main API routing, `writer_complete()` callback, static `temp_count` |
| `software/api/attachment_writer.h` | `TempfileWriter` class definition |
| `software/api/attachment_reu.h` | `REUWriter` class definition |
| `software/filesystem/ramdisk.cc` | RAM disk initialization |
| `target/u64/riscv/ultimate/linker.x` | RAM disk memory allocation |

---

## Testing the Fix

After applying the fixes:

1. Run the reproduction script for 1000+ iterations
2. Verify no degradation in performance
3. Verify no increase in memory usage over time
4. Verify temp files are properly cleaned up:
   - Check `/Temp/` directory should remain empty or near-empty
   - Monitor RAM disk free space via file browser
5. Test all affected endpoints:
   - `machine:writemem`
   - `runners:sidplay`, `runners:load_prg`, `runners:run_prg`, `runners:run_crt`
   - `runners:modplay`
   - `drives:mount`, `drives:load_rom`
   - `configs`

---

## Why This Bug Wasn't Caught

1. **Typical usage patterns** - Most users don't make 300+ API calls in a single session
2. **Power cycling "fixes" it** - Users naturally power cycle, which clears the RAM disk
3. **No monitoring** - The firmware has no monitoring for temp file accumulation or memory leaks
4. **Misleading error message** - "Could not read data from attachment" doesn't indicate filesystem full
5. **Intermittent appearance** - Appears to be random API failures rather than a progressive issue

---

## Conclusion

This is a **systemic resource leak bug** affecting the entire REST API. The fix requires three small changes:

1. Add `delete writer;` in `writer_complete()` to free TempfileWriter objects
2. Add file deletion calls in `~TempfileWriter()` to clean up temp files
3. Add `delete this;` in REUWriter's `eTerminate` case to free REUWriter objects

All changes are minimal, low-risk, and straightforward to implement.

---

## References

- Ultimate 64 Firmware Repository: https://github.com/GideonZ/1541ultimate
- REST API Documentation: https://1541u-documentation.readthedocs.io/
- FatFs Library (used for RAM disk): http://elm-chan.org/fsw/ff/00index_e.html
