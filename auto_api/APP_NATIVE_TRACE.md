# Trace Native App Print Arguments

Use this when you want the values passed by the Liene app itself, not the
values passed by our Python wrapper.

There are two different phases:

- `libplt_generator.dylib`: earlier cut-path generation, often triggered before
  print submission.
- `libdevice_sdk.dylib`: later device job submission.

If you want to know what the app passed into the cut generator, start with the
`libplt_generator.dylib` section below. `createPrintCutJob` is too late for
that.

## Earlier: Trace PLT Generation

These are the relevant exports/symbols in `libplt_generator.dylib`:

- `_plt_generate_from_file`
- `_plt_generate_from_data`
- `HTPLTGenerator::generatePLTStringWithImage(cv::Mat const&, std::string const&, double, double, int, double)`

Start LLDB:

```bash
lldb -- "$HOME/Applications/Liene Photo Debug.app/Contents/MacOS/Liene Photo"
```

At the `(lldb)` prompt:

```lldb
breakpoint delete
breakpoint set -s libplt_generator.dylib -n _plt_generate_from_file
breakpoint set -s libplt_generator.dylib -n _plt_generate_from_data
breakpoint set -s libplt_generator.dylib -r 'HTPLTGenerator::generatePLTStringWithImage'
run
```

Then perform the earlier action in the app that generates or refreshes the cut
outline.

### Read Arguments At `_plt_generate_from_file`

Signature:

```c
plt_generate_from_file(
    const char* image_path,
    const char* config_json,
    int media_type,
    double dilation,
    double angle,
    double kp)
```

Under x86_64 LLDB:

- `rdi`: `image_path`
- `rsi`: `config_json`
- `edx`: `media_type`
- `xmm0`: `dilation`
- `xmm1`: `angle`
- `xmm2`: `kp`

Commands:

```lldb
register read rdi rsi rdx
register read xmm0 xmm1 xmm2
memory read --format c --size 1 --count 260 $rdi
memory read --format c --size 1 --count 400 $rsi
```

If `config_json` is null, LLDB will show `0x0` for `rsi`.

### Read Arguments At `_plt_generate_from_data`

Signature:

```c
plt_generate_from_data(
    const unsigned char* data,
    int width,
    int height,
    int channels,
    const char* config_json,
    int media_type,
    double dilation,
    double angle,
    double kp)
```

Under x86_64 LLDB:

- `rdi`: pixel data
- `esi`: width
- `edx`: height
- `ecx`: channels
- `r8`: `config_json`
- `r9d`: `media_type`
- `xmm0`: `dilation`
- `xmm1`: `angle`
- `xmm2`: `kp`

Commands:

```lldb
register read rdi rsi rdx rcx r8 r9
register read xmm0 xmm1 xmm2
memory read --format c --size 1 --count 400 $r8
memory read --format x --size 1 --count 32 $rdi
```

### Read Arguments At `HTPLTGenerator::generatePLTStringWithImage`

Demangled signature:

```c++
HTPLTGenerator::generatePLTStringWithImage(
    cv::Mat const&,
    std::string const&,
    double,
    double,
    int,
    double)
```

This is the internal implementation behind the PLT logs like
`HTPLTGenerator --------After findContours`.

The scalar values are still the useful part to inspect:

```lldb
register read xmm0 xmm1 xmm2
register read rdx
```

`rdx` is the `std::string` argument. If the wrapper passed JSON config or a
path-like string through here, this is the place to inspect it more deeply.

## Launch

```bash
lldb -- "$HOME/Applications/Liene Photo Debug.app/Contents/MacOS/Liene Photo"
```

At the `(lldb)` prompt:

```lldb
breakpoint delete
breakpoint set -s libdevice_sdk.dylib -r 'DeviceSDK::createPrintCutJob'
breakpoint set -s libdevice_sdk.dylib -r 'DeviceSDK::sendJobData'
breakpoint set -s libdevice_sdk.dylib -r 'DeviceSDK::resumePrinter'
run
```

Then trigger the app action you care about, usually `Cut`.

## What To Read At `createPrintCutJob`

The app is currently running the x86_64 slice under LLDB, so the relevant
register mapping is:

- `rsi`: `PrintCutJobParams*`
- `rdx`: print JPG bytes
- `rcx`: cut PLT bytes
- `r8`: `unsigned int* out_job_id`
- `r9`: callback
- `*(void**)($rsp+8)`: user data

Dump the argument values:

```lldb
register read rsi rdx rcx r8 r9 rsp
memory read --format d --size 4 --count 7 $rsi
expr -- (void)printf("userData=%p\n", *(void**)($rsp+8))
memory read --format x --size 1 --count 16 $rdx
memory read --format x --size 1 --count 64 $rcx
memory read --format c --size 1 --count 64 $rcx
```

`memory read --format d --size 4 --count 7 $rsi` expands to:

1. `channel`
2. `copies`
3. `media_size`
4. `media_type`
5. `job_type`
6. `print_file_size`
7. `cut_file_size`

If you want the actual buffers on disk, use the sizes you just read:

```lldb
memory read -r -b -o /tmp/app_print.jpg -c <print_file_size> $rdx
memory read -r -b -o /tmp/app_cut.plt -c <cut_file_size> $rcx
```

## What To Read At `sendJobData`

For `DeviceSDK::sendJobData(unsigned int, unsigned char const*, int, ...)`:

- `esi`: device job id
- `rdx`: payload pointer
- `ecx`: payload length
- `r8`: callback
- `r9`: user data

Commands:

```lldb
register read rsi rdx rcx r8 r9
memory read --format x --size 1 --count 64 $rdx
memory read --format c --size 1 --count 64 $rdx
```

If you want the raw payload:

```lldb
memory read -r -b -o /tmp/send_job_data.bin -c <payload_length> $rdx
```

## Notes

- If the printed JPG already has the background composited in, you will see it
  in `/tmp/app_print.jpg`.
- `createPrintCutJob` is the cleanest breakpoint for separating the print JPG
  from the cut PLT because the app passes them as separate pointers there.
