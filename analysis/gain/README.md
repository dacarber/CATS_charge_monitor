# Per-pixel gain calibration

Tools to measure the gain of every pixel of the LArPix 10×10 tile (100 chips × 49 routed channels):

    g_i = S_chip × r_i        [mV/ke-]

- **r_i** is the relative gain of pixel i, from the on-chip test pulse. It is precise from pixel to pixel, but its absolute scale is unknown, because the injection capacitor has about 10 % uncertainty.
- **S_chip** is the absolute scale, from cosmic-muon tracks at the anode. There the charge has drifted almost no distance, so it can be compared with the expected MIP dQ/dx. A run gives only about one measurement per pixel, so each measurement is divided by its pixel's r_i and the results are pooled per chip.

| Step | Script | Input → output |
|---|---|---|
| 1. Pulser scan (hardware) | `pulser_gain_scan.py` (in `larpix-10x10-scripts`) | tile → `<tile_id>-pulser-gain-scan_<ts>.h5` |
| 2. Relative gain | `pulser_relative_gain.py` | scan → `<prefix>_relgain.csv` |
| 3. Track dQ/dx at the anode | `anode_pixel_dqdx.py` | CATS_analyzer outputs → `<prefix>_measurements.h5` |
| 4. Combine | `combine_pixel_gains.py` | steps 2 + 3 → `<prefix>_final_gains.csv` / `.json` |

Steps 1 and 2 are also steps in the DAQ GUI and options 17 and 18 of the text menu (`run_larpix_scripts.py`). Steps 3 and 4 are command-line only. Every script prints its full option list with `--help`.

## Setup

- **Where things must be:**
  - `pulser_gain_scan.py` belongs in `larpix-10x10-scripts/` and runs from that folder: it imports `base` and reads `io/pacman.json` from there.
  - The menu and the GUI run `pulser_relative_gain.py` from `ndlar_39Ar_reco/charge_reco/CATS_analysis/gain/`.
  - The DAQ machine needs its own copies of both.
- **Python packages:** numpy, scipy, h5py, matplotlib and pyyaml. The scripts run from any folder. They find the pixel layout at `../../charge_layout/layout-2.4.0.yaml` relative to this folder; `--layout` overrides it.
- **Pedestal:** take a pedestal run close in time to the data you analyse. `pedestal_qc.py` writes a `*recursive-pedestal*.h5`, which you pass with `--pedestal`. See [Pedestals](#pedestals).
- **Shortcut** used in the commands below:

  ```bash
  GAIN=/path/to/ndlar_39Ar_reco/charge_reco/CATS_analysis/gain
  ```

## 1. Pulser scan (hardware)

- **GUI:** on the flow page, the *Pulser gain scan* step follows *Find thresholds*. Pick the hydra file and the ASIC config folder (from `threshold_qc.py`), and leave the optional fields empty to use the defaults.
- **Menu:** option 17, with the same choices.
- **Command line,** from `larpix-10x10-scripts/`. Before the first full scan, try one chip and three channels:

  ```bash
  python3 pulser_gain_scan.py --controller_config <hydra>.json --config_name <asic_config_dir> --chip_key 1-1-11 --channels "[0,1,2]"
  ```

  If the efficiency summary printed at the end shows those channels triggering, scan the whole tile:

  ```bash
  python3 pulser_gain_scan.py --controller_config <hydra>.json --config_name <asic_config_dir>
  ```

| Option | Default | Meaning |
|---|---|---|
| `--pulse_dacs` | `[5,10,15,20,25,30,40,50]` | pulse amplitudes, in DAC counts below `--start_dac` |
| `--start_dac` / `--min_dac` | 255 / 100 | test-pulse DAC baseline, and the lowest value a pulse may reach (stays clear of the DAC non-linearity around 70–80) |
| `--n_pulses` | 10 | pulses per channel and amplitude |
| `--window` | 0.05 s | read time after each pulse |
| `--channels` | the 49 routed channels | JSON list of channels to pulse |
| `--chip_key` | every chip | scan only this chip, e.g. `1-1-11` |
| `--mask_others` | off | mask the pulsed chips' other channels during each pulse |
| `--disabled_list` | none | JSON file `{chip_key or "All": [channels]}` of channels to leave out |

- **How it pulses:** one channel number at a time, on every chip at once. The test pulse is switched off again after each channel, so pulses don't pile up.
- **Output:**
  - The GUI writes to `runs/<descriptor>/pulser_gain_runs/`, and the menu to `<descriptor>/pulser_gain_runs/`.
  - The standard larpix log goes into `logs/` below that.
  - Run from the command line, both files land in the current folder.

## 2. Relative gain

- **GUI or menu:** use the *Pulser relative gain* step, or menu option 18, and pick the scan. The results go to `pulser_gain_runs/analysis/`.
- **Command line:**

  ```bash
  python3 $GAIN/pulser_relative_gain.py <scan>.h5 -o <out_dir>/<name>
  ```

- **The fit:** for each pixel, the script fits ADC against pulse amplitude. A point enters the fit only if the channel triggered on at least 90 % of its pulses (`--eff_min`) and its mean ADC is at most 230 (`--adc_max`, which keeps clear of saturation at 255).
- **No pedestal needed:** the gain is the fitted slope. `--pedestal` only adds a check plot of each fit's intercept against the pedestal.

`<name>_relgain.csv` has one row per pixel:

| Column | Meaning |
|---|---|
| `status` | `ok`, `no_hits`, `few_points`, `bad_slope`, or `nonlinear` (χ²/ndf above `--chi2_max`, default 25) |
| `slope_adc_per_dac`, `slope_err` | the fitted gain and its error |
| `rel_gain_tile` | slope divided by the tile median; step 4 uses this column |
| `rel_gain_chip` | slope divided by the chip median |
| `eff50_dac` | pulse amplitude at which the channel triggers half the time |

Also written:
- `<name>_chips.csv`: per-chip summary
- `<name>_summary.png`: maps and histograms
- `<name>_fits.png`: example fits
- `<name>_pedestal.png`: intercept against pedestal, only with `--pedestal`

## 3. Track dQ/dx at the anode

**Input:** CATS_analyzer outputs.
- **Making them:** from `charge_reco/CATS_analysis/`, run `python3 CATS_analyzer.py -i '/path/to/clustered/*.h5'`. The clustered files need saved hits (`--save_hits=True`, which the GUI and menu pass).
  - Each category is written one folder above the input's folder: `Anode_cathode/`, `all_tracks/`, `Stopping_muon/`, `PDS_Hit/`, `No_PDS_Hit/`.
  - Only CATS outputs carry the track endpoints that `mst_end` needs. The other methods also run on a plain clustered file.
  - Every category needs more than 50 hits.
  - `all_tracks` also needs fewer than 200 hits. The window is `NHIT_MIN`/`NHIT_MAX` in `selections/all_track.py`, and the same window is in `Charge_cluster_analysis.py`. On Oct 2025 it removes only 6 of 189 usable tracks, because usable tracks have 61–187 hits (5th–95th percentile).
  - `all_tracks` keeps clusters that have a matched light trigger and a valid edge start, and skips any cluster that reaches past both x = 148 mm and y = 144 mm. Anode–cathode crossers go only to `Anode_cathode/`.
  - The original `Charge_cluster_analysis.py` has no corner rule and classifies anode–cathode crossers differently, so its `all_tracks` keeps a few more clusters.
- **Use** `all_tracks/*_all_track_hit_data.h5` with `--t0 ext_trig`. These light-triggered tracks are the sample whose pixel charge is proportional to path length. Oct 2025: Q ≈ 13.6 mV/mm · dx + 5.7 mV.
- **Cross-check only:** anode–cathode crossers (`Anode_cathode/*_ac_track_data.h5`, default `--t0 first_hit`) are far from proportional. On the merged sample in `SingleCube/data/tracks`, Q ≈ 5 mV/mm · dx + 50 mV. Causes: a pixel is dead for ~2.8 µs after it triggers, and neighbouring pixels fire on induced charge.
- **Several files:** list them, or give a wildcard pattern. Quote the pattern (`'path/*.h5'`) to let the script expand it. All files in one call are pooled into one analysis.
  - Anything that isn't a CATS output is skipped with a one-line reason: a folder, a missing file, a non-HDF5 file, or an HDF5 file without `clusters`/`hits`. The run stops with an error only if no input can be read.
  - A name pattern (`*_all_track_hit_data.h5`) is still safer than a bare `*`, which would also pool in any other track sample in the folder.
  - With `--t0 ext_trig`, use one call per run: the trigger offset and the pedestal apply to every file in a call. Then pool the runs in step 4.

**a) Find the run's light-trigger offset.** It changes from run to run:

```bash
python3 $GAIN/anode_pixel_dqdx.py <run>_ac_track_data.h5 --t0 ext_trig --pedestal <pedestal>.h5 -o offset_check
```

`offset_check_diagnostics.png` has a t0 cross-check panel showing each track's first hit minus its light-trigger time. If the hits come before the trigger, set `--trig_offset_us` to minus that lead. Oct 2025: hits ~0.4 µs early, so −0.5. Feb 2025: about 0.

**b) Measure:**

```bash
python3 $GAIN/anode_pixel_dqdx.py <run>_all_track_hit_data.h5 --t0 ext_trig --trig_offset_us -0.5 --pedestal <pedestal>.h5 -o light_<run>
```

What to read in the printout:
- **`flat-pedestal q: True`** means the file still has the clustering's old flat pedestal, and your `--pedestal` was applied. `False` means the file was clustered after the pedestal fix; see [Pedestals](#pedestals).
- **The method table** gives, for each method: the number of measurements and pixels, the MPV with a bootstrap error, the same in e⁻/mV, and the single-measurement spread.
- **`pixel charge vs path length: Q ≈ a·dx + b`:** a small `b` means charge is proportional to path length. Look at this line before trusting a gain.

Methods (`--methods`; by default all are run):

| Method | Which anode pixels become measurements |
|---|---|
| `all` | every anode pixel with a chord of at least `--min_chord_mm` |
| `center` | up to `--center_k` (1) pixels nearest the track axis, within `--center_dmax_mm` (2.2 mm); ties go to the longer chord; charge is never used. Step 4's default. |
| `start_hit` | the pixel of the track's earliest hit |
| `mst_end` | whichever stored track endpoint is earlier in time |
| `max_q` | the highest-charge pixel; biased high, for comparison only |

The printout also has a `track_sum` row: total charge over total path length across each track's anode pixels.

Other options:

| Option | Default | What it does |
|---|---|---|
| `--min_chord_mm` | 3 | drops short chords: a pixel fires only once its charge passes the trigger threshold, so short chords that do fire read high |
| `--anode_window_us` | 3 (first_hit), 5 (ext_trig) | drift time that counts as "at the anode" |
| `--charge` | `pixel` | `pixel`: all of a pixel's hits and its full chord, up to `--max_pixel_z_mm` (15). `window`: only hits inside the anode window |
| `--lifetime_us` | off | per-hit electron-lifetime correction |
| `--efield` / `--muon_p_gev` | 475.5 V/cm / 4 GeV | inputs to the expected MIP dQ/dx |
| `--max_tracks` | all | caps the number of tracks, for quick tests |
| `--pixel_hist_method` | `all` | which method's measurements fill the per-pixel histograms; `all` covers every pixel the other methods pick |
| `--no_pixel_hists` | off | skips the per-pixel PDF |

Outputs:
- `<prefix>_measurements.h5`: per-track records and every measurement, with all settings stored as attributes
- `<prefix>_pixels_<method>.csv`: per-pixel table for each method
- `<prefix>_methods.png`, `<prefix>_diagnostics.png`, `<prefix>_maps_<method>.png`: plots
- `<prefix>_dqdx.png`: dQ/dx in mV/mm over all pixels, one panel per method
- `<prefix>_pixel_dqdx.pdf`: a dQ/dx histogram for every pixel with data
  - Page 1 pools all pixels.
  - Then there is one page per chip. Each pixel's cell sits where the pixel sits on the tile, with the pooled shape in grey for comparison.
  - It takes about 0.5 s per chip page, under a minute for the whole tile; `--no_pixel_hists` skips it.

## 4. Combine

```bash
python3 $GAIN/combine_pixel_gains.py --tracks light_*_measurements.h5 --pulser <name>_relgain.csv -o tile_gains
```

- **What it does:** each track measurement is divided by its pixel's `rel_gain_tile`, and the results are pooled per chip. Every pixel then gets a gain, even if no track crossed it.
- **More runs:** list several measurement files (wildcards work). Don't mix light-triggered and anode–cathode samples: their effective gains differ.
- **Without `--pulser`:** track-only mode, in which every pixel gets r = 1.
- **Per-chip or global scale:** a chip needs at least 15 measurements (`--min_chip_n`) for its own scale; below that it uses the global scale. `--scale global` forces one scale for the whole tile.
- **How the scale is computed:** S = κ × median. κ is the MPV/median ratio from one peak fit to the pooled measurements. κ is the same for every pixel, so its uncertainty is printed on its own as the "peak shape" error. It limits the absolute scale only, not chip-to-chip or pixel-to-pixel ratios.

The printout gives:
- the global scale, with its median and peak-shape errors
- a χ² test of whether the chip scales differ from one global scale
- the anchor-pixel variant: the scale set only by pixels with at least `--anchor_min_n` (10) measurements
- validation pulls for pixels with at least `--n_val` (3) measurements; a pull width above 1 means the pulser is missing some pixel-to-pixel spread, and the script estimates how much
- how much more data 10 % and 5 % precision would need

Outputs:
- `<prefix>_final_gains.csv`: each pixel's gain in mV/ke⁻ and its error
- `<prefix>_final_gains.json`: gains keyed `"chip-channel"`, plus the global scale, κ and their errors
- `<prefix>_combine.png`

## Things to watch

### Pedestals

Until 2026-11-20, the `charge_reco` clustering ignored the per-pixel pedestal file and gave every hit a flat 580 mV pedestal. The fix (in `loading.py`, `build_events.py` and `charge_clustering.py`) is not in every checkout, so check which kind of file you have:
- **Flat-pedestal files** (`flat-pedestal q: True`): the scripts recover the exact ADC values and apply your `--pedestal`. You choose the pedestal.
- **Files clustered with the fix:** the clustering already subtracted the pedestal file named in `input_config.py`. The scripts use the charges as stored and ignore `--pedestal`. To change the pedestal, point the clustering config at a newer file and re-cluster.
- **Pedestal JSONs:** `anode_pixel_dqdx.py` subtracts 0.5 ADC from a pedestal JSON by default, because the existing ndlar JSONs, written by the old `loading.load_pedestals`, sit 0.5 ADC high. A JSON written by the fixed clustering has no such offset, so add `--no_ped_json_fix` for one of those. A pedestal `.h5` needs no flag.

### Statistics

As of Oct 2025, light-triggered tracks:
- **Sample size:** about 160 `center` measurements, at most about one per pixel. That gives one global scale, with a ±27 % peak-shape error.
- **Spread:** a single measurement scatters by about 60 %. A pixel would need ~60 measurements for a 10 % absolute gain, so per-pixel gains from tracks alone aren't feasible. That is why the pulser supplies r_i.
- **Per-chip scales:** they need about 37 times the Oct-2025 sample for 10 %. Pool runs as they come in.
- **MPV errors are bootstrap spreads.** At this sample size the fitted peak moves ~30 % between resamples, while the median moves ~1 %.

### The gain so far

The 2025 data give an effective MIP-response gain of about 2.3–2.6 mV/ke⁻ (380–440 e⁻/mV). That was measured with the Jan-2024 pedestals, so redo it with a pedestal run from the same period before quoting it.

## Files

| File | What it is |
|---|---|
| `gain_core.py` | shared helpers: layout, pixel ids, ADC recovery, pedestal loading, peak fit, expected MIP dQ/dx, tile maps |
| `pulser_relative_gain.py` | step 2 |
| `anode_pixel_dqdx.py` | step 3 |
| `combine_pixel_gains.py` | step 4 |
| `pulser_gain_scan.py` (in `larpix-10x10-scripts`) | step 1, the DAQ scan |
