import argparse
import ctypes as ct
import subprocess
import sys
import time
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from scipy.signal import butter, sosfiltfilt

import brl_data as bd
from dwfconstants import (
    DwfStateDone,
    filterDecimate,
    trigsrcDetectorAnalogIn,
    trigtypeEdge,
)

# ===== HARDWARE & SIGNAL CONSTANTS =====
FREQUENCY = 24e6
LOWCUT = 1e6
HIGHCUT = 3e6

SAMPLES = 150
DURATION = SAMPLES / FREQUENCY

CYCLES = 10
INTERVAL = 0.1

TRIG_LEVEL = 1.0
TRIG_OFFSET_PC = 0.6
TRIG_OFFSET_NS = 0
TRIG_POS = (DURATION * TRIG_OFFSET_PC) + (TRIG_OFFSET_NS * 1e-9)

PVREF = 0.15
NVREF = -0.1
VCM = round((PVREF + NVREF) / 2, 8)
LSB = (PVREF - NVREF) / 4096

# Column schema for brl_data.datafile.set_metadata()
COL_NAMES = ["Cycle", "Timestamp", "Level", "OR"]
COL_TYPES = [int, int, float, int]
COL_NOTES = [
    "Capture cycle index (1..N, or -1 for averaged waveform)",
    'X-axis. Divide by frequency to get timestamp value in seconds.',
    'Filtered level value from the transducer. Directly related to but not the same as voltage.',
    'Out-of-range indication. A 1 indicates an offscale reading.',
]


def load_dwf_library():
    if sys.platform.startswith("win"):
        return ct.cdll.dwf
    if sys.platform.startswith("darwin"):
        return ct.cdll.LoadLibrary("/Library/Frameworks/dwf.framework/dwf")
    return ct.cdll.LoadLibrary("libdwf.so")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scopeAutoF26",
        description="Ultrasound data capture script",
        epilog="Stuck? Contact tomasini@uw.edu",
    )
    parser.add_argument("-p", "--path", default="./outputs", help="Path to output directory")
    parser.add_argument("-d", "--dataset", default="misc", help="User-defined dataset flag")
    parser.add_argument("-t", "--temperature", type=float, default=0.0, help="Specimen temperature (°C)")
    parser.add_argument("-f", "--force", type=float, default=0.0, help="Static contact force (N)")
    parser.add_argument("-c", "--comment", default="", help="Additional remarks (optional)")
    parser.add_argument("-i", "--initials", default="UW", help="Operator initials (overridden if in brl_data.conf)")
    parser.add_argument("-p", "--plot", action="store_true", help="Display averaged waveform plot")
    return parser.parse_args()


def verify_git_context(repo_dir: Path) -> None:
    """Warn clearly if repo_dir lacks a git history, since brl_data calls `git log` unconditionally."""
    result = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        bd.brl_error(
            f"Directory '{repo_dir}' is not a Git repository. "
            "brl_data requires `git log` to succeed when creating datafiles.",
            fatal=True,
        )


def init_brl_datafile(args: argparse.Namespace) -> bd.datafile:
    """Initialize and configure a brl_data.datafile instance."""
    script_dir = Path(__file__).resolve().parent
    verify_git_context(script_dir)

    safe_dataset = args.dataset.replace(".", "_")

    df = bd.datafile(
        descrip_str=f"ultrasound_{safe_dataset}",
        user_initials=args.initials,
        testtype="production",
    )
    df.dataN = len(COL_NAMES)

    # Point git_repo_folder to the script's directory unless overridden by brl_data.conf
    if not df.config_file_used:
        df.set_git_folder(str(script_dir))

    # Resolve absolute path so set_data_folder() never sees '.' in the folder string
    output_dir = (Path(args.path) / args.dataset).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    df.set_data_folder(str(output_dir))

    # Populate required schema metadata (Names, Types, Notes, Ncols, GitLatestCommit)
    df.set_metadata(COL_NAMES, COL_TYPES.copy(), COL_NOTES)

    # Attach experiment-specific parameters
    df.metadata.d.update({
        "Dataset": args.dataset,
        "N": SAMPLES,
        "Cycles": CYCLES,
        "VCM": VCM,
        "Temperature (C)": args.temperature,
        "Force (N)": args.force,
        "Remarks": args.comment,
        "Frequency": FREQUENCY,
        "Bandpass range": [LOWCUT, HIGHCUT],
    })

    return df


def connect_ad2(dwf) -> ct.c_int:
    version = ct.create_string_buffer(16)
    dwf.FDwfGetVersion(version)
    print(f"DWF Version: {version.value.decode()}")

    device_count = ct.c_int()
    dwf.FDwfEnum(ct.c_int(0), ct.byref(device_count))
    if device_count.value == 0:
        bd.brl_error("No devices found.", fatal=True)

    hdwf = ct.c_int()
    devicename = ct.create_string_buffer(64)
    serialnum = ct.create_string_buffer(16)

    for i in range(device_count.value):
        dwf.FDwfEnumDeviceName(ct.c_int(i), devicename)
        dwf.FDwfEnumSN(ct.c_int(i), serialnum)
        print(f"Device {i + 1}: {devicename.value.decode()} ({serialnum.value.decode()})")

        dwf.FDwfDeviceOpen(ct.c_int(i), ct.byref(hdwf))
        if hdwf.value != 0:
            return hdwf

        szerr = ct.create_string_buffer(512)
        dwf.FDwfGetLastErrorMsg(szerr)
        print(f"Failed to open device: {szerr.value.decode()}")

    bd.brl_error("Failed to open device.", fatal=True)
    return hdwf


def configure_ad2(dwf, hdwf: ct.c_int) -> None:
    dwf.FDwfDeviceAutoConfigureSet(hdwf, ct.c_int(0))
    dwf.FDwfAnalogInChannelEnableSet(hdwf, ct.c_int(-1), ct.c_int(1))
    dwf.FDwfAnalogInFrequencySet(hdwf, ct.c_double(FREQUENCY))
    dwf.FDwfAnalogInChannelRangeSet(hdwf, ct.c_int(-1), ct.c_double(10))
    dwf.FDwfAnalogInBufferSizeSet(hdwf, ct.c_int(SAMPLES))
    dwf.FDwfAnalogInChannelFilterSet(hdwf, ct.c_int(-1), filterDecimate)
    dwf.FDwfAnalogInConfigure(hdwf, ct.c_int(1), ct.c_int(0))

    dwf.FDwfAnalogInTriggerSourceSet(hdwf, trigsrcDetectorAnalogIn)
    dwf.FDwfAnalogInTriggerChannelSet(hdwf, ct.c_int(1))
    dwf.FDwfAnalogInTriggerTypeSet(hdwf, trigtypeEdge)
    dwf.FDwfAnalogInTriggerPositionSet(hdwf, ct.c_double(TRIG_POS))
    dwf.FDwfAnalogInTriggerLevelSet(hdwf, ct.c_double(TRIG_LEVEL))

    print("Waiting for voltage to stabilize...")
    time.sleep(2)
    print("Done")
    dwf.FDwfAnalogInConfigure(hdwf, ct.c_int(1), ct.c_int(1))


def convert_to_adc(voltages: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    low_bound = NVREF - (LSB / 2)
    high_bound = PVREF - (LSB / 2)

    out_of_range = ((voltages < low_bound) | (voltages > high_bound)).astype(int)
    levels = ((voltages - VCM) / (PVREF - NVREF)) * 4096
    levels = np.clip(levels, -2048, 2047)
    return levels, out_of_range


def capture_cycle(dwf, hdwf: ct.c_int, sos: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    sts = ct.c_byte()
    while True:
        dwf.FDwfAnalogInStatus(hdwf, ct.c_int(1), ct.byref(sts))
        if sts.value == DwfStateDone.value:
            break
        time.sleep(0.001)

    samples_ch0 = (ct.c_double * SAMPLES)()
    dwf.FDwfAnalogInStatusData(hdwf, 0, samples_ch0, SAMPLES)

    raw_data = np.ctypeslib.as_array(samples_ch0)
    filtered_data = sosfiltfilt(sos, raw_data)
    return convert_to_adc(filtered_data)


def main() -> None:
    args = parse_arguments()
    dwf = load_dwf_library()
    hdwf = None
    df = None

    sos = butter(4, [LOWCUT, HIGHCUT], btype="bandpass", output="sos", fs=FREQUENCY)

    try:
        df = init_brl_datafile(args)
        hdwf = connect_ad2(dwf)
        configure_ad2(dwf, hdwf)

        all_captures = np.zeros((CYCLES, SAMPLES))
        timestamps = np.arange(SAMPLES)

        # Validates metadata, records OpenTime, runs check_code_version(), and opens CSV
        df.open(mode="w")

        for cycle in range(CYCLES):
            levels, out_of_range = capture_cycle(dwf, hdwf, sos)
            all_captures[cycle] = levels

            for t, lvl, or_flag in zip(timestamps, levels, out_of_range):
                df.write([cycle + 1, int(t), float(lvl), int(or_flag)])

            time.sleep(INTERVAL)

        # Write averaged waveform under Cycle = -1
        average = np.mean(all_captures, axis=0)
        for t, avg_lvl in zip(timestamps, average):
            df.write([-1, int(t), float(avg_lvl), 0])

        print(f"Data written to {df.name}")

        if args.plot:
            plt.plot(timestamps, average, "-", label="Average ADC Level")
            plt.xlabel("Sample Index")
            plt.ylabel("Level")
            plt.title(df.name)
            plt.grid(True)
            plt.legend()
            plt.show()

    finally:
        if df is not None and df.fd is not None and not df.fd.closed:
            df.close()
        if hdwf is not None:
            dwf.FDwfDeviceCloseAll()


if __name__ == "__main__":
    main()
