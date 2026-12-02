import os
import csv
import time
import warnings
from datetime import datetime

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.transforms import blended_transform_factory
from scipy import signal, stats

from sqdtoolz.Utilities.DataFitting import *
from laboneq_applications.experiments import echo
from sqdtoolz.Experiments.Experimental.ExpZIqubit import ExpZIqubit
from sqdtoolz.Experiments.Experimental.ExpZIT1 import ExpZIT1
from sqdtoolz.Experiments.Experimental.ExpZIRamsey import ExpZIRamsey


class ExpZICoherenceStatistics:
    """
    Repeated T1 / T2* / T2echo measurements for coherence statistics.

    Usage:
        exp = ExpZICoherenceStatistics('CohStats', lab.CONFIG('ZI'), lab.HAL('QPU'), ['Q0', 'Q1'],
                                       total_time_minutes=12*60)
        exp.run(lab)                         # acquires, saves .npz, then calls post_process()
        exp.post_process(bounds={"T1": (1e-6, 2e-3)})   # re-analyse the last acquisition
        ExpZICoherenceStatistics.analyse_file('261110_143005_CohStats.npz')   # any old file

    Keyword arguments:
        do_T1, do_T2star, do_T2echo   : enable each measurement (default True)
        num_repetitions               : number of iterations
        total_time_minutes            : stop after this wall-clock time (max_iterations caps the loop)
        max_iterations                : cap used when only total_time_minutes is given (default 300)
        update_qubits_live            : write fitted values to the HAL each iteration (default True).
                                        Required: the values recorded are read back from the HAL.
        flag_stale_values             : record NaN when a HAL value did not change since the previous
                                        iteration, i.e. the fit failed / update was skipped (default True)
        t1_times | (t1_max, t1_points)
        ramsey_times | (ramsey_max_time, ramsey_num_points), ramsey_detuning (scalar or per-qubit list)
        echo_times | (echo_max_time, echo_num_points)
          Sweep arrays may be a single 1D array (used for all qubits) or a list with one array per qubit.
        save_dir                      : directory for the .npz (default: current working directory)
    """

    def __init__(self, name, expt_config, hal_QPU, qubit_ids, **kwargs):
        assert isinstance(qubit_ids, list), "Pass qubit_ids as a list of strings, i.e. ['Q0', 'Q1']."
        self._name = name
        self._expt_config = expt_config
        self._qpu = hal_QPU
        self._qubit_ids = qubit_ids
        self._qubits = [self._qpu.get_qubit_obj(q) for q in self._qubit_ids]
        n = len(self._qubit_ids)

        self._update_qubits_live = kwargs.pop('update_qubits_live', True)
        if not self._update_qubits_live:
            warnings.warn("update_qubits_live=False: coherence values are read back from the HAL, so no "
                          "statistics will be recorded (all values will be NaN).")
        self._flag_stale = kwargs.pop('flag_stale_values', True)

        # experiment options ('do_rabi' accepted for backwards compatibility)
        self._do_T1 = kwargs.pop('do_T1', kwargs.pop('do_rabi', True))
        self._do_T2star = kwargs.pop('do_T2star', True)
        self._do_T2echo = kwargs.pop('do_T2echo', True)
        assert self._do_T1 or self._do_T2star or self._do_T2echo, "Enable at least one measurement."

        self._num_repetitions = kwargs.pop('num_repetitions', None)
        self._total_time_minutes = kwargs.pop('total_time_minutes', None)
        if self._num_repetitions is None and self._total_time_minutes is None:
            self._num_repetitions = 100
            print("Repeating for 100 measurement cycles.")
        self._max_iterations = kwargs.pop('max_iterations', 300)
        self._save_dir = kwargs.pop('save_dir', os.getcwd())

        # T1 sweep
        if 't1_times' in kwargs:
            assert 't1_max' not in kwargs, "Do not supply 't1_max' if supplying 't1_times'"
            assert 't1_points' not in kwargs, "Do not supply 't1_points' if supplying 't1_times'"
            self._t1_times = self._per_qubit_sweep(kwargs.pop('t1_times'), 't1_times')
        else:
            self._t1_times = [np.linspace(0, kwargs.pop('t1_max', 1000e-6), kwargs.pop('t1_points', 25))] * n

        # Ramsey sweep
        det = kwargs.pop('ramsey_detuning', 2e6)
        if np.ndim(det) == 0:
            self._ramsey_detuning = [det] * n
        else:
            assert len(det) == n, "'ramsey_detuning' must be a scalar or have one entry per qubit."
            self._ramsey_detuning = list(det)
        if 'ramsey_times' in kwargs:
            assert 'ramsey_max_time' not in kwargs, "Do not supply 'ramsey_max_time' if supplying 'ramsey_times'"
            assert 'ramsey_num_points' not in kwargs, "Do not supply 'ramsey_num_points' if supplying 'ramsey_times'"
            self._ramsey_times = self._per_qubit_sweep(kwargs.pop('ramsey_times'), 'ramsey_times')
        else:
            self._ramsey_times = [np.linspace(0, kwargs.pop('ramsey_max_time', 20e-6),
                                              kwargs.pop('ramsey_num_points', 40))] * n

        # Echo sweep
        if 'echo_times' in kwargs:
            assert 'echo_max_time' not in kwargs, "Do not supply 'echo_max_time' if supplying 'echo_times'"
            assert 'echo_num_points' not in kwargs, "Do not supply 'echo_num_points' if supplying 'echo_times'"
            self._echo_times = self._per_qubit_sweep(kwargs.pop('echo_times'), 'echo_times')
        else:
            self._echo_times = [np.linspace(0, kwargs.pop('echo_max_time', 400e-6),
                                            kwargs.pop('echo_num_points', 25))] * n

        if kwargs:
            warnings.warn(f"Unused keyword arguments: {list(kwargs.keys())}")

        self._save_path = None

    def _per_qubit_sweep(self, val, name):
        """Accept one 1D sweep for all qubits, or a list with one sweep per qubit."""
        n = len(self._qubit_ids)
        if len(val) and np.ndim(val[0]) == 0:
            return [np.asarray(val)] * n
        assert len(val) == n, f"'{name}' must be a 1D array or a list with one array per qubit."
        return [np.asarray(v) for v in val]

    @staticmethod
    def _read_param(lab, q, attr):
        try:
            return float(getattr(lab.HAL(q), attr))
        except (TypeError, ValueError, AttributeError):
            return np.nan

    # ------------------------------------------------------------------ acquisition
    def run(self, lab, post_process=True, show_plots=True):
        n = len(self._qubit_ids)
        # (key, HAL attribute, enabled, storage)
        records = {'T1': ('T1GE', self._do_T1, [[] for _ in range(n)]),
                   'T2star': ('T2GE_star', self._do_T2star, [[] for _ in range(n)]),
                   'T2echo': ('T2GE', self._do_T2echo, [[] for _ in range(n)])}
        # Values in the HAL before starting - used to detect fits that did not update the HAL
        last = {k: [self._read_param(lab, q, attr) for q in self._qubit_ids] for k, (attr, _, _) in records.items()}
        timestamps = []

        n_max = self._num_repetitions if self._num_repetitions is not None else self._max_iterations
        formatted_date = datetime.now().strftime("%y%m%d_%H%M%S")
        t_start = time.time()
        t_iter_end = None

        lab.group_open(self._name)
        try:
            for it in range(n_max):
                elapsed_min = (time.time() - t_start) / 60
                if self._num_repetitions is not None:
                    print(f"Iteration {it + 1}/{self._num_repetitions}  ({elapsed_min:.1f} min elapsed)")
                else:
                    print(f"Iteration {it + 1}  ({elapsed_min:.1f}/{self._total_time_minutes} min, "
                          f"max {self._max_iterations} iterations)")

                last_exp = None
                if self._do_T1:
                    exp = ExpZIT1('T1', lab.CONFIG('ZI'), lab.HAL('QPU'), self._qubit_ids,
                                  delays=self._t1_times, update=False, ZI_plot=False, dont_show_plot=True)
                    lab.run_single(exp, disable_ZI_logging=True)
                    if self._update_qubits_live:
                        exp.update_qubits()
                    last_exp = exp

                if self._do_T2star:
                    exp = ExpZIRamsey('T2star', lab.CONFIG('ZI'), lab.HAL('QPU'), self._qubit_ids,
                                      delays=self._ramsey_times, detunings=self._ramsey_detuning,
                                      update=False, ZI_plot=False, dont_show_plot=True)
                    lab.run_single(exp, disable_ZI_logging=True)
                    if self._update_qubits_live:
                        exp.update_qubits(t2_only=True)
                    last_exp = exp

                if self._do_T2echo:
                    exp = ExpZIqubit('T2echo', lab.CONFIG('ZI'), echo, lab.HAL('QPU'), self._qubit_ids,
                                     delays=self._echo_times, update=self._update_qubits_live, ZI_plot=False)
                    lab.run_single(exp)
                    last_exp = exp

                if last_exp is not None:
                    last_exp.close_all_read_files()

                # Record values read back from the HAL
                for i, q in enumerate(self._qubit_ids):
                    print(f" {q}")
                    for key, (attr, enabled, store) in records.items():
                        if not enabled:
                            continue
                        val = self._read_param(lab, q, attr) if self._update_qubits_live else np.nan
                        stale = self._flag_stale and np.isfinite(val) and val == last[key][i]
                        if stale:
                            store[i].append(np.nan)
                            print(f"  {key:<7}: unchanged since last iteration (fit failed?) -> NaN")
                        else:
                            store[i].append(val)
                            last[key][i] = val
                            print(f"  {key:<7}: {val * 1e6:.2f}us")
                timestamps.append(time.time())

                if it == 0:
                    t_iter_end = time.time()
                if self._total_time_minutes is not None and \
                        (time.time() - t_start) / 60 > self._total_time_minutes:
                    break
        except KeyboardInterrupt:
            print("Interrupted - saving the data acquired so far.")
        finally:
            lab.group_close()
            self._save_data(formatted_date, records, timestamps, t_start, t_iter_end)

        if post_process and self._save_path is not None:
            self.post_process(show=show_plots)
        return self._save_path

    def _save_data(self, formatted_date, records, timestamps, t_start, t_iter_end):
        n_done = len(timestamps)
        if n_done == 0:
            print("No complete iterations - nothing saved.")
            return

        def arr(key):
            _, enabled, store = records[key]
            if not enabled:
                return np.zeros((len(self._qubit_ids), 0))
            return np.array([s[:n_done] for s in store], dtype=float)

        os.makedirs(self._save_dir, exist_ok=True)
        self._save_path = os.path.join(self._save_dir, f'{formatted_date}_{self._name}.npz')
        np.savez(self._save_path,
                 t1_data=arr('T1'), t2star_data=arr('T2star'), t2echo_data=arr('T2echo'),
                 measurement_time=(t_iter_end - t_start) if t_iter_end is not None else np.nan,
                 timestamps=np.array(timestamps), t_start=t_start,
                 qubit_ids=np.array(self._qubit_ids))
        print(f"Saved {n_done} iterations to {self._save_path}")

    # ------------------------------------------------------------------ post-processing
    def post_process(self, file_path=None, show=True, qubit_ids=None, bounds=None, z_thresh=5.0,
                     rolling_window=10, outdir=None):
        """
        Analyse the last acquisition (or any .npz from this experiment given by file_path).

        qubit_ids      : labels (default: taken from the file)
        bounds         : dict metric -> (lo, hi) in seconds for rejecting failed fits,
                         e.g. {'T1': (1e-6, 2e-3)}; metrics: T1, T2star, T2echo, Tphi_star, Tphi_echo
        z_thresh       : robust (MAD) z-score outlier cut; None disables
        rolling_window : iterations in the rolling mean/std of the time traces
        outdir         : figure/CSV directory (default: <file stem>_analysis next to the file)

        Produces per qubit: time traces (real time + iteration) with rolling mean and marginal
        histograms; distributions (T and rate histograms, KDE, Gaussian, Q-Q); spectral analysis
        (Welch PSD of dT/T with 1/f^alpha fit, Allan deviation, autocorrelation); metric-metric
        correlations. Plus a cross-qubit correlation matrix, summary plot and statistics CSV.
        Returns the statistics as a list of dicts. After calling, the individual plot_* methods
        can be called again, e.g. exp.plot_spectral(0, show=True).
        """
        file_path = file_path or self._save_path
        assert file_path is not None, "No data file: call run() first or pass file_path."
        self._pp_load(file_path, qubit_ids=qubit_ids, bounds=bounds, z_thresh=z_thresh,
                      rolling_window=rolling_window, outdir=outdir)
        self._pp_run_all(show=show)
        return self._pp_stats_rows

    @classmethod
    def analyse_file(cls, file_path, show=True, **kwargs):
        """Analyse an existing .npz without the hardware / HAL objects. Returns the experiment object."""
        obj = cls.__new__(cls)
        obj._save_path = file_path
        obj.post_process(file_path, show=show, **kwargs)
        return obj

    # ---- analysis constants
    _FILE_KEYS = {'T1': 't1_data', 'T2star': 't2star_data', 'T2echo': 't2echo_data'}
    _ORDER = ['T1', 'T2star', 'T2echo', 'Tphi_star', 'Tphi_echo']
    _BASE = ['T1', 'T2star', 'T2echo']
    _LABELS = {'T1': r'$T_1$', 'T2star': r'$T_2^*$', 'T2echo': r'$T_2^{\mathrm{echo}}$',
              'Tphi_star': r'$T_\phi^*$', 'Tphi_echo': r'$T_\phi^{\mathrm{echo}}$'}
    _RATE_LABELS = {'T1': r'$\Gamma_1$', 'T2star': r'$\Gamma_2^*$', 'T2echo': r'$\Gamma_2^{\mathrm{echo}}$',
                       'Tphi_star': r'$\Gamma_\phi^*$', 'Tphi_echo': r'$\Gamma_\phi^{\mathrm{echo}}$'}
    _COLORS = {'T1': 'tab:blue', 'T2star': 'tab:orange', 'T2echo': 'tab:green',
              'Tphi_star': 'tab:red', 'Tphi_echo': 'tab:purple'}

    # ----------------------------------------------------------------------------- helpers
    @staticmethod
    def _pp_valid_mask(x, bounds=None, z_thresh=5.0):
        """Finite, positive, inside optional (lo, hi) bounds, and within z_thresh robust sigmas of the median."""
        with np.errstate(invalid='ignore'):
            m = np.isfinite(x) & (x > 0)
            if bounds is not None:
                lo, hi = bounds
                if lo is not None:
                    m &= x >= lo
                if hi is not None:
                    m &= x <= hi
            if z_thresh is not None and m.sum() > 4:
                med = np.median(x[m])
                mad = 1.4826 * np.median(np.abs(x[m] - med))
                if mad > 0:
                    m &= np.abs(x - med) <= z_thresh * mad
        return m

    @staticmethod
    def _pp_rolling(y, w):
        """Centred rolling mean/std ignoring NaNs."""
        n, h = len(y), w // 2
        mean, std = np.full(n, np.nan), np.full(n, np.nan)
        for j in range(n):
            seg = y[max(0, j - h): j + h + 1]
            seg = seg[np.isfinite(seg)]
            if len(seg) >= 2:
                mean[j], std[j] = seg.mean(), seg.std(ddof=1)
        return mean, std

    @staticmethod
    def _pp_bimodality_coefficient(x):
        """Sarle's bimodality coefficient; > 5/9 ~ 0.555 suggests a bi/multimodal distribution."""
        n = len(x)
        if n < 4:
            return np.nan
        g = stats.skew(x, bias=False)
        k = stats.kurtosis(x, bias=False)
        return (g ** 2 + 1) / (k + 3 * (n - 1) ** 2 / ((n - 2) * (n - 3)))

    # ----------------------------------------------------------------------------- main class

    def _pp_load(self, path, qubit_ids=None, bounds=None, z_thresh=5.0, rolling_window=10, outdir=None):
        """
        path           : .npz file from ExpZICoherenceStatistics
        qubit_ids      : list of labels (else taken from file, else Q0, Q1, ...)
        bounds         : dict metric -> (lo, hi) in seconds for rejecting failed fits,
                         e.g. {'T1': (1e-6, 2e-3)}. Applies to derived Tphi_* as well.
        z_thresh       : robust z-score (MAD) cut; None disables
        rolling_window : window (iterations) for rolling mean/std
        outdir         : figure/CSV directory (default: <file stem>_analysis next to the file)
        """
        self._pp_path = path
        self._pp_stem = os.path.splitext(os.path.basename(path))[0]
        self._pp_outdir = outdir or os.path.join(os.path.dirname(os.path.abspath(path)), self._pp_stem + '_analysis')
        self._pp_bounds = bounds or {}
        self._pp_z_thresh = z_thresh
        self._pp_window = rolling_window

        f = np.load(path, allow_pickle=True)
        self._pp_raw = {}
        for key, fkey in self._FILE_KEYS.items():
            if fkey in f.files:
                arr = np.asarray(f[fkey], dtype=float)
                if arr.size:
                    self._pp_raw[key] = np.atleast_2d(arr)
        if not self._pp_raw:
            raise ValueError(f'No coherence data found in {path}')
        self._pp_n_qubits = next(iter(self._pp_raw.values())).shape[0]
        self._pp_n_iter = min(v.shape[1] for v in self._pp_raw.values())
        for k in self._pp_raw:
            self._pp_raw[k] = self._pp_raw[k][:, :self._pp_n_iter]

        if qubit_ids is not None:
            self._pp_qubit_ids = list(qubit_ids)
        elif 'qubit_ids' in f.files:
            self._pp_qubit_ids = [str(q) for q in f['qubit_ids']]
        else:
            self._pp_qubit_ids = [f'Q{i}' for i in range(self._pp_n_qubits)]
        assert len(self._pp_qubit_ids) == self._pp_n_qubits, 'qubit_ids length does not match data'

        # ---- time axis (seconds)
        self._pp_time_known = True
        if 'timestamps' in f.files:
            ts = np.asarray(f['timestamps'], dtype=float)[:self._pp_n_iter]
            self._pp_t = ts - ts[0]
        elif 'measurement_time' in f.files and float(f['measurement_time']) > 0:
            self._pp_t = np.arange(self._pp_n_iter) * float(f['measurement_time'])
        else:
            self._pp_t = np.arange(self._pp_n_iter, dtype=float)
            self._pp_time_known = False
        total = self._pp_t[-1] - self._pp_t[0] if self._pp_n_iter > 1 else 0.0
        if not self._pp_time_known:
            self._pp_t_scale, self._pp_t_unit = 1.0, 'iteration'
        elif total > 3 * 3600:
            self._pp_t_scale, self._pp_t_unit = 3600.0, 'h'
        elif total > 180:
            self._pp_t_scale, self._pp_t_unit = 60.0, 'min'
        else:
            self._pp_t_scale, self._pp_t_unit = 1.0, 's'
        self._pp_t_plot = self._pp_t / self._pp_t_scale
        self._pp_dt = total / (self._pp_n_iter - 1) if self._pp_n_iter > 1 else 1.0   # mean sampling interval
        self._pp_f_unit = 'Hz' if self._pp_time_known else '1/iteration'
        self._pp_lag_unit = 's' if self._pp_time_known else 'iterations'

        self._pp_clean()
        self._pp_metrics = [k for k in self._ORDER if k in self._pp_data]
        self._pp_base_metrics = [k for k in self._BASE if k in self._pp_data]

    # ------------------------------------------------------------------ cleaning / derived
    def _pp_clean(self):
        self._pp_data = {}
        for k, arr in self._pp_raw.items():
            clean = np.full_like(arr, np.nan)
            for i in range(self._pp_n_qubits):
                m = self._pp_valid_mask(arr[i], self._pp_bounds.get(k), self._pp_z_thresh)
                clean[i, m] = arr[i, m]
            self._pp_data[k] = clean
        # Pure dephasing: 1/Tphi = 1/T2 - 1/(2 T1), only where both are valid in the same iteration
        if 'T1' in self._pp_data:
            with np.errstate(divide='ignore', invalid='ignore'):
                g1 = 1.0 / self._pp_data['T1']
                for src, dst in (('T2star', 'Tphi_star'), ('T2echo', 'Tphi_echo')):
                    if src in self._pp_data:
                        gphi = 1.0 / self._pp_data[src] - 0.5 * g1
                        tphi = np.where(gphi > 0, 1.0 / gphi, np.nan)
                        for i in range(self._pp_n_qubits):
                            m = self._pp_valid_mask(tphi[i], self._pp_bounds.get(dst), self._pp_z_thresh)
                            tphi[i, ~m] = np.nan
                        self._pp_data[dst] = tphi

    def _pp_rejected(self, k, i):
        """Indices where a measured value existed but was rejected (rug marks on the time trace)."""
        if k not in self._pp_raw:
            return np.zeros(self._pp_n_iter, bool)
        return ~np.isfinite(self._pp_data[k][i])

    # ------------------------------------------------------------------ series transforms
    def _pp_uniform(self, x):
        """Resample valid points onto a uniform grid (linear interpolation across rejected points)."""
        v = np.isfinite(x)
        if v.sum() < 8:
            return None
        grid = self._pp_t[0] + np.arange(self._pp_n_iter) * self._pp_dt
        return np.interp(grid, self._pp_t[v], x[v])

    def _pp_fractional(self, x):
        y = self._pp_uniform(x)
        if y is None:
            return None
        return y / np.mean(y) - 1.0

    def _pp_psd(self, x):
        """Welch PSD of fractional fluctuations dT/<T> (units 1/Hz) with a power-law fit."""
        y = self._pp_fractional(x)
        if y is None:
            return None
        fs = 1.0 / self._pp_dt
        n = len(y)
        nper = n // 4 if n >= 128 else max(8, n // 2)
        f, P = signal.welch(y, fs=fs, nperseg=nper, detrend='constant', scaling='density')
        f_raw, P_raw = signal.periodogram(y, fs=fs, detrend='constant', scaling='density')
        sel = (f > 0) & (P > 0)
        alpha, A = np.nan, np.nan
        if sel.sum() >= 3:
            slope, icpt = np.polyfit(np.log10(f[sel]), np.log10(P[sel]), 1)
            alpha, A = -slope, 10 ** icpt
        return dict(f=f, P=P, f_raw=f_raw, P_raw=P_raw, alpha=alpha, A=A)

    def _pp_allan(self, x):
        """Overlapping Allan deviation of fractional fluctuations."""
        y = self._pp_fractional(x)
        if y is None:
            return None
        N = len(y)
        ms = np.unique(np.logspace(0, np.log10(max(1, N // 3)), 25).astype(int))
        c = np.concatenate([[0.0], np.cumsum(y)])
        tau, adev, err = [], [], []
        for m in ms:
            avg = (c[m:] - c[:-m]) / m
            d = avg[m:] - avg[:-m]
            if len(d) < 2:
                continue
            a = np.sqrt(0.5 * np.mean(d ** 2))
            tau.append(m * self._pp_dt)
            adev.append(a)
            err.append(a / np.sqrt(N / m))
        return dict(tau=np.array(tau), adev=np.array(adev), err=np.array(err))

    def _pp_acf(self, x):
        """Autocorrelation of fractional fluctuations; tau_c = first lag where ACF < 1/e."""
        y = self._pp_fractional(x)
        if y is None:
            return None
        y = y - y.mean()
        N = len(y)
        r = np.correlate(y, y, 'full')[N - 1:]
        if r[0] <= 0:
            return None
        r = r / r[0]
        lag = np.arange(N) * self._pp_dt
        below = np.where(r < 1 / np.e)[0]
        tau_c = lag[below[0]] if len(below) else np.nan
        return dict(lag=lag, acf=r, tau_c=tau_c, band=1.96 / np.sqrt(N))

    # ------------------------------------------------------------------ statistics
    def _pp_statistics(self):
        rows = []
        drift_key = f'drift_us_per_{self._pp_t_unit}'
        for i, q in enumerate(self._pp_qubit_ids):
            for k in self._pp_metrics:
                x = self._pp_data[k][i]
                v = np.isfinite(x)
                row = dict(qubit=q, metric=k, n_valid=int(v.sum()),
                           n_rejected=int(self._pp_n_iter - v.sum()))
                if v.sum() < 4:
                    rows.append(row)
                    continue
                us = x[v] * 1e6
                q25, q50, q75 = np.percentile(us, [25, 50, 75])
                rate = 1e-3 / x[v]                                   # 1/ms
                lr = stats.linregress(self._pp_t_plot[v], us)
                sp, ac = self._pp_psd(x), self._pp_acf(x)
                row.update(mean_us=us.mean(), std_us=us.std(ddof=1), median_us=q50, iqr_us=q75 - q25,
                           min_us=us.min(), max_us=us.max(), cv_pct=100 * us.std(ddof=1) / us.mean(),
                           rate_mean_per_ms=rate.mean(), rate_std_per_ms=rate.std(ddof=1),
                           **{drift_key: lr.slope}, drift_p=lr.pvalue,
                           bimodality=self._pp_bimodality_coefficient(us),
                           psd_alpha=sp['alpha'] if sp else np.nan,
                           corr_time_s=ac['tau_c'] if ac else np.nan)
                rows.append(row)
            # T2/(2T1) - how close to the T1 limit
            for k in ('T2star', 'T2echo'):
                if k in self._pp_data and 'T1' in self._pp_data:
                    ratio = self._pp_data[k][i] / (2 * self._pp_data['T1'][i])
                    ratio = ratio[np.isfinite(ratio)]
                    if len(ratio):
                        rows.append(dict(qubit=q, metric=f'{k}/(2T1)', n_valid=len(ratio),
                                         mean_us=np.nan, median_us=np.nan,
                                         ratio_median=np.median(ratio), ratio_mean=ratio.mean()))
        self._pp_stats_rows = rows
        return rows

    def _pp_print_statistics(self, rows=None):
        rows = rows or self._pp_statistics()
        hdr = f"{'qubit':>6} {'metric':>14} {'N':>4} {'rej':>4} {'mean':>9} {'std':>8} {'median':>9} " \
              f"{'IQR':>8} {'CV%':>6} {'drift/'+self._pp_t_unit:>11} {'BC':>5} {'alpha':>6} {'tau_c[s]':>9}"
        print(f'\nCoherence statistics: {self._pp_path}   (times in us)')
        print(hdr)
        print('-' * len(hdr))
        dk = f'drift_us_per_{self._pp_t_unit}'
        for r in rows:
            if 'ratio_median' in r:
                print(f"{r['qubit']:>6} {r['metric']:>14} {r['n_valid']:>4}      "
                      f"median ratio = {r['ratio_median']:.3f}")
                continue
            g = lambda key, fmt: format(r[key], fmt) if key in r and np.isfinite(r[key]) else '-'
            print(f"{r['qubit']:>6} {r['metric']:>14} {r['n_valid']:>4} {r.get('n_rejected', 0):>4} "
                  f"{g('mean_us', '9.2f'):>9} {g('std_us', '8.2f'):>8} {g('median_us', '9.2f'):>9} "
                  f"{g('iqr_us', '8.2f'):>8} {g('cv_pct', '6.1f'):>6} {g(dk, '11.3f'):>11} "
                  f"{g('bimodality', '5.2f'):>5} {g('psd_alpha', '6.2f'):>6} {g('corr_time_s', '9.0f'):>9}")
        print('BC > 0.555 suggests bimodality (telegraphic switching); alpha = PSD exponent S ~ 1/f^alpha.\n')

    def _pp_save_csv(self, rows=None):
        rows = rows or self._pp_statistics()
        keys = []
        for r in rows:
            keys += [k for k in r if k not in keys]
        fn = os.path.join(self._pp_outdir, f'{self._pp_stem}_statistics.csv')
        with open(fn, 'w', newline='') as fh:
            w = csv.DictWriter(fh, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
        return fn

    # ------------------------------------------------------------------ plotting
    def _pp_save_fig(self, fig, name, show):
        os.makedirs(self._pp_outdir, exist_ok=True)
        fn = os.path.join(self._pp_outdir, f'{self._pp_stem}_{name}.png')
        fig.savefig(fn, dpi=150, bbox_inches='tight')
        if show:
            plt.show()
        else:
            plt.close(fig)
        return fn

    def plot_time_traces(self, i, show=False):
        q, mets = self._pp_qubit_ids[i], self._pp_metrics
        fig = plt.figure(figsize=(13, 2.5 * len(mets) + 0.8))
        gs = GridSpec(len(mets), 2, width_ratios=[5, 1], wspace=0.03, hspace=0.12, top=0.93)
        ax0 = None
        for r, k in enumerate(mets):
            c = self._COLORS[k]
            ax = fig.add_subplot(gs[r, 0], sharex=ax0)
            ax0 = ax0 or ax
            axh = fig.add_subplot(gs[r, 1], sharey=ax)
            y = self._pp_data[k][i] * 1e6
            v = np.isfinite(y)
            ax.plot(self._pp_t_plot[v], y[v], '.-', lw=0.6, ms=3, color=c, alpha=0.6)
            rm, rs = self._pp_rolling(y, self._pp_window)
            ax.plot(self._pp_t_plot, rm, color=c, lw=2, label=f'rolling mean (w={self._pp_window})')
            ax.fill_between(self._pp_t_plot, rm - rs, rm + rs, color=c, alpha=0.18, lw=0)
            if v.any():
                ax.axhline(np.median(y[v]), ls='--', color='k', lw=0.8, label='median')
            rej = self._pp_rejected(k, i)
            if rej.any():
                trans = blended_transform_factory(ax.transData, ax.transAxes)
                ax.plot(self._pp_t_plot[rej], np.full(rej.sum(), 0.03), '|', color='red', ms=10,
                        transform=trans, label=f'rejected ({rej.sum()})')
            ax.set_ylabel(f'{self._LABELS[k]} (µs)')
            ax.grid(alpha=0.3)
            ax.legend(loc='upper right', fontsize=7, ncol=3)
            if r < len(mets) - 1:
                plt.setp(ax.get_xticklabels(), visible=False)
            if r == 0 and self._pp_time_known:
                dtp = self._pp_dt / self._pp_t_scale
                sec = ax.secondary_xaxis('top', functions=(lambda t: t / dtp, lambda n: n * dtp))
                sec.set_xlabel('Iteration')
            if v.sum() > 3:
                axh.hist(y[v], bins='auto', orientation='horizontal', density=True, color=c, alpha=0.5)
                if np.ptp(y[v]) > 0:
                    yy = np.linspace(y[v].min(), y[v].max(), 200)
                    axh.plot(stats.gaussian_kde(y[v])(yy), yy, color=c, lw=1.5)
            plt.setp(axh.get_yticklabels(), visible=False)
            axh.set_xticks([])
        ax.set_xlabel(f'Time ({self._pp_t_unit})' if self._pp_time_known else 'Iteration')
        fig.suptitle(f'{q}: coherence time traces', y=0.99)
        return self._pp_save_fig(fig, f'{q}_time_traces', show)

    def plot_distributions(self, i, show=False):
        q, mets = self._pp_qubit_ids[i], self._pp_metrics
        fig, axs = plt.subplots(len(mets), 3, figsize=(14, 2.9 * len(mets)), squeeze=False)
        for r, k in enumerate(mets):
            c = self._COLORS[k]
            x = self._pp_data[k][i]
            x = x[np.isfinite(x)]
            if len(x) < 4:
                for a in axs[r]:
                    a.text(0.5, 0.5, 'insufficient data', ha='center', transform=a.transAxes)
                continue
            us, rate = x * 1e6, 1e-3 / x
            for a, d, lab in ((axs[r, 0], us, f'{self._LABELS[k]} (µs)'),
                              (axs[r, 1], rate, f'{self._RATE_LABELS[k]} (1/ms)')):
                a.hist(d, bins='auto', density=True, color=c, alpha=0.5, edgecolor='white')
                dd = np.linspace(d.min() - 0.1 * np.ptp(d), d.max() + 0.1 * np.ptp(d), 300)
                if np.ptp(d) > 0:
                    a.plot(dd, stats.gaussian_kde(d)(dd), color=c, lw=2, label='KDE')
                    a.plot(dd, stats.norm.pdf(dd, d.mean(), d.std(ddof=1)), 'k--', lw=1, label='Gaussian')
                q25, q50, q75 = np.percentile(d, [25, 50, 75])
                a.axvline(q50, color='k', lw=1)
                a.axvspan(q25, q75, color='grey', alpha=0.15, label='IQR')
                a.set_xlabel(lab)
                a.legend(fontsize=7)
            txt = (f'mean = {us.mean():.2f} µs\nstd = {us.std(ddof=1):.2f} µs\n'
                   f'median = {np.median(us):.2f} µs\nCV = {100 * us.std(ddof=1) / us.mean():.1f}%\n'
                   f'skew = {stats.skew(us):.2f}\nBC = {self._pp_bimodality_coefficient(us):.2f}\nN = {len(us)}')
            axs[r, 0].text(0.02, 0.97, txt, transform=axs[r, 0].transAxes, va='top', fontsize=7,
                           bbox=dict(boxstyle='round', fc='white', alpha=0.8))
            axs[r, 0].set_ylabel('density')
            (osm, osr), (sl, ic, rr) = stats.probplot(us, dist='norm')
            axs[r, 2].plot(osm, osr, '.', color=c)
            axs[r, 2].plot(osm, sl * osm + ic, 'k--', lw=1)
            axs[r, 2].set_xlabel('theoretical normal quantile')
            axs[r, 2].set_ylabel(f'{self._LABELS[k]} (µs)')
            axs[r, 2].set_title(f'Q-Q plot, $R^2$ = {rr ** 2:.3f}', fontsize=9)
        for a in axs.flat:
            a.grid(alpha=0.3)
        fig.suptitle(f'{q}: distributions')
        fig.tight_layout()
        return self._pp_save_fig(fig, f'{q}_distributions', show)

    def plot_spectral(self, i, show=False):
        q, mets = self._pp_qubit_ids[i], self._pp_metrics
        fig, axs = plt.subplots(len(mets), 3, figsize=(14, 2.9 * len(mets)), squeeze=False)
        for r, k in enumerate(mets):
            c = self._COLORS[k]
            x = self._pp_data[k][i]
            sp, al, ac = self._pp_psd(x), self._pp_allan(x), self._pp_acf(x)
            if sp is None:
                for a in axs[r]:
                    a.text(0.5, 0.5, 'insufficient data', ha='center', transform=a.transAxes)
                continue
            a = axs[r, 0]
            m = sp['f_raw'] > 0
            a.loglog(sp['f_raw'][m], sp['P_raw'][m], color=c, alpha=0.25, lw=0.8, label='periodogram')
            m = sp['f'] > 0
            a.loglog(sp['f'][m], sp['P'][m], 'o-', color=c, ms=3, label='Welch')
            if np.isfinite(sp['alpha']):
                a.loglog(sp['f'][m], sp['A'] * sp['f'][m] ** (-sp['alpha']), 'k--', lw=1,
                         label=fr'$A/f^{{\alpha}}$, $\alpha$={sp["alpha"]:.2f}')
            a.set_xlabel(f'frequency ({self._pp_f_unit})')
            a.set_ylabel(f'$S_{{\\delta T/T}}$ (1/{self._pp_f_unit})' if self._pp_time_known else r'$S_{\delta T/T}$')
            a.set_title(f'{self._LABELS[k]} PSD (fractional)', fontsize=9)
            a.legend(fontsize=7)
            a = axs[r, 1]
            if al is not None and len(al['tau']):
                a.errorbar(al['tau'], al['adev'], yerr=al['err'], fmt='o-', color=c, ms=3, capsize=2)
                a.loglog(al['tau'], al['adev'][0] * (al['tau'] / al['tau'][0]) ** -0.5, 'k:', lw=1,
                         label=r'white noise $\tau^{-1/2}$')
                a.set_xscale('log')
                a.set_yscale('log')
                a.legend(fontsize=7)
            a.set_xlabel(f'averaging time τ ({self._pp_lag_unit})')
            a.set_ylabel(r'Allan dev. $\sigma_{\delta T/T}(\tau)$')
            a.set_title(f'{self._LABELS[k]} Allan deviation', fontsize=9)
            a = axs[r, 2]
            if ac is not None:
                n = len(ac['lag']) // 2
                lag = ac['lag'][:n] / self._pp_t_scale
                a.plot(lag, ac['acf'][:n], '.-', color=c, ms=3)
                a.axhspan(-ac['band'], ac['band'], color='grey', alpha=0.2, label='95% white-noise band')
                a.axhline(1 / np.e, color='k', ls=':', lw=1)
                if np.isfinite(ac['tau_c']):
                    a.axvline(ac['tau_c'] / self._pp_t_scale, color='k', ls='--', lw=1,
                              label=f"τ_c = {ac['tau_c'] / self._pp_t_scale:.3g} {self._pp_t_unit}")
                a.legend(fontsize=7)
            a.set_xlabel(f'lag ({self._pp_t_unit})' if self._pp_time_known else 'lag (iterations)')
            a.set_ylabel('autocorrelation')
            a.set_title(f'{self._LABELS[k]} autocorrelation', fontsize=9)
        for a in axs.flat:
            a.grid(alpha=0.3, which='both')
        fig.suptitle(f'{q}: spectral analysis of fluctuations '
                     f'(Nyquist = {0.5 / self._pp_dt:.3g} {self._pp_f_unit})')
        fig.tight_layout()
        return self._pp_save_fig(fig, f'{q}_spectral', show)

    def plot_correlations(self, i, show=False):
        q, mets = self._pp_qubit_ids[i], self._pp_base_metrics
        pairs = [(a, b) for j, a in enumerate(mets) for b in mets[j + 1:]]
        if not pairs:
            return None
        fig, axs = plt.subplots(1, len(pairs), figsize=(5 * len(pairs), 4.3), squeeze=False)
        for a, (k1, k2) in zip(axs[0], pairs):
            x, y = self._pp_data[k1][i] * 1e6, self._pp_data[k2][i] * 1e6
            v = np.isfinite(x) & np.isfinite(y)
            if v.sum() < 4:
                a.text(0.5, 0.5, 'insufficient data', ha='center', transform=a.transAxes)
                continue
            sc = a.scatter(x[v], y[v], c=self._pp_t_plot[v], cmap='viridis', s=14)
            lr = stats.linregress(x[v], y[v])
            xx = np.linspace(x[v].min(), x[v].max(), 50)
            a.plot(xx, lr.slope * xx + lr.intercept, 'k--', lw=1)
            rho, p_s = stats.spearmanr(x[v], y[v])
            a.set_title(f'Pearson r = {lr.rvalue:.2f} (p={lr.pvalue:.2g})\n'
                        f'Spearman ρ = {rho:.2f} (p={p_s:.2g})', fontsize=9)
            a.set_xlabel(f'{self._LABELS[k1]} (µs)')
            a.set_ylabel(f'{self._LABELS[k2]} (µs)')
            a.grid(alpha=0.3)
            fig.colorbar(sc, ax=a, label=f'time ({self._pp_t_unit})' if self._pp_time_known else 'iteration')
        fig.suptitle(f'{q}: correlations between coherence metrics')
        fig.tight_layout()
        return self._pp_save_fig(fig, f'{q}_correlations', show)

    def plot_correlation_matrix(self, show=False):
        series = [(q, k, self._pp_data[k][i]) for i, q in enumerate(self._pp_qubit_ids) for k in self._pp_base_metrics]
        n = len(series)
        if n < 2:
            return None
        M = np.full((n, n), np.nan)
        for a in range(n):
            for b in range(n):
                v = np.isfinite(series[a][2]) & np.isfinite(series[b][2])
                if v.sum() >= 4 and np.ptp(series[a][2][v]) > 0 and np.ptp(series[b][2][v]) > 0:
                    M[a, b] = np.corrcoef(series[a][2][v], series[b][2][v])[0, 1]
        labels = [f'{q} {self._LABELS[k]}' for q, k, _ in series]
        fig, ax = plt.subplots(figsize=(1.0 * n + 3, 0.9 * n + 2))
        im = ax.imshow(M, cmap='RdBu_r', vmin=-1, vmax=1)
        ax.set_xticks(range(n), labels, rotation=45, ha='right')
        ax.set_yticks(range(n), labels)
        for a in range(n):
            for b in range(n):
                if np.isfinite(M[a, b]):
                    ax.text(b, a, f'{M[a, b]:.2f}', ha='center', va='center', fontsize=8,
                            color='white' if abs(M[a, b]) > 0.6 else 'black')
        fig.colorbar(im, ax=ax, label='Pearson r')
        ax.set_title('Correlation matrix (all qubits / metrics, same iteration)')
        fig.tight_layout()
        return self._pp_save_fig(fig, 'correlation_matrix', show)

    def plot_summary(self, show=False):
        mets = self._pp_metrics
        nq = self._pp_n_qubits
        w = 0.8 / len(mets)
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(max(9, 2.5 * nq + 6), 4.3))
        for j, k in enumerate(mets):
            med, lo, hi, cv = [], [], [], []
            for i in range(nq):
                x = self._pp_data[k][i]
                x = x[np.isfinite(x)] * 1e6
                if len(x) >= 2:
                    q25, q50, q75 = np.percentile(x, [25, 50, 75])
                    med.append(q50); lo.append(q50 - q25); hi.append(q75 - q50)
                    cv.append(100 * x.std(ddof=1) / x.mean())
                else:
                    med.append(np.nan); lo.append(0); hi.append(0); cv.append(np.nan)
            pos = np.arange(nq) + (j - (len(mets) - 1) / 2) * w
            a1.bar(pos, med, w, yerr=[lo, hi], capsize=3, color=self._COLORS[k], label=self._LABELS[k])
            a2.bar(pos, cv, w, color=self._COLORS[k], label=self._LABELS[k])
        for a in (a1, a2):
            a.set_xticks(range(nq), self._pp_qubit_ids)
            a.grid(alpha=0.3, axis='y')
            a.legend(fontsize=8)
        a1.set_ylabel('median (µs), error bars = IQR')
        a2.set_ylabel('coefficient of variation (%)')
        a1.set_title('Typical coherence')
        a2.set_title('Relative fluctuation')
        fig.tight_layout()
        return self._pp_save_fig(fig, 'summary', show)

    # ------------------------------------------------------------------ driver
    def _pp_run_all(self, show=False):
        os.makedirs(self._pp_outdir, exist_ok=True)
        rows = self._pp_statistics()
        self._pp_print_statistics(rows)
        files = [self._pp_save_csv(rows)]
        for i in range(self._pp_n_qubits):
            files += [self.plot_time_traces(i, show), self.plot_distributions(i, show),
                      self.plot_spectral(i, show), self.plot_correlations(i, show)]
        files += [self.plot_correlation_matrix(show), self.plot_summary(show)]
        files = [f for f in files if f]
        print(f'Saved {len(files)} files to {self._pp_outdir}')
        return files