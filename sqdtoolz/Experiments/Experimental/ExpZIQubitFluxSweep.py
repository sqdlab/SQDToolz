from sqdtoolz.Experiments.Experimental.ExpZIqubit import ExpZIqubit
from sqdtoolz.Experiments.Experimental.ExpZIRes import ExpZIRes
from sqdtoolz.Experiments.Experimental.ExpZIT1 import ExpZIT1
from sqdtoolz.Experiments.Experimental.ExpZIRamsey import ExpZIRamsey
from sqdtoolz.Experiments.Experimental.ExpZIRabi import ExpZIRabi
from sqdtoolz.Experiments.Experimental.ExpZIQubitSpec import ExpZIQubitSpec
from laboneq_applications.experiments import resonator_spectroscopy, qubit_spectroscopy, echo
from sqdtoolz.Variable import VariablePropertyTransient
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from sqdtoolz.Utilities.FileIO import FileIODirectory
from pathlib import Path
from scipy.ndimage import median_filter
import sqdtoolz as stz

class ExpZIQubitFluxSweep:
    def __init__(self, name, expt_config, hal_QPU, qubit_ids, qubit_frequencies=None, res_frequencies=None, flux_range=None, flux_var=None, **kwargs):
        #Allow a single qubit_id (str) or a list for multiple qubits.
        if isinstance(qubit_ids, str):
            qubit_ids = [qubit_ids]
            if qubit_frequencies is not None and not isinstance(qubit_frequencies, list):
                qubit_frequencies = [qubit_frequencies]
            if res_frequencies is not None and not isinstance(res_frequencies, list):
                res_frequencies = [res_frequencies]

        assert isinstance(qubit_ids, list) and all(isinstance(q, str) for q in qubit_ids), \
            "Supply qubit_ids as a single string (one qubit) or a list of strings (multiple qubits)."

        self._qubit_ids = qubit_ids
        self._name = name
        self._expt_config = expt_config
        self._hal_QPU = hal_QPU

        #Options to also measure coherence
        self._measure_t1 = kwargs.pop('measure_t1', False)
        self._measure_t2star = kwargs.pop('measure_t2star', False)
        self._measure_t2echo = kwargs.pop('measure_t2echo', False)
        self._do_rabi = False
        if self._measure_t1 or self._measure_t2echo or self._measure_t2star:
            self._do_rabi = True

        #Settings used only when auto-generating sweeps from qubit properties (ignored if the corresponding array/range is supplied explicitly).
        qubit_freq_span = kwargs.pop('qubit_freq_span', 1e9)
        qubit_freq_pts = kwargs.pop('qubit_freq_pts', 201)
        res_freq_span = kwargs.pop('res_freq_span', 15e6)
        res_freq_pts = kwargs.pop('res_freq_pts', 201)
        flux_span = kwargs.pop('flux_span', 1)
        flux_pts = kwargs.pop('flux_pts', 25)

        #Default qubit_frequencies to a span around each qubit's GE drive frequency.
        if qubit_frequencies is None:
            qubit_frequencies = [
                np.linspace(self._hal_QPU.get_qubit_obj(qid).DriveGE - (0.8 * qubit_freq_span),
                            self._hal_QPU.get_qubit_obj(qid).DriveGE + (0.2 * qubit_freq_span),
                            qubit_freq_pts)
                for qid in self._qubit_ids
            ]
        assert len(qubit_frequencies) == len(self._qubit_ids), \
            "Supply qubit_frequencies as a list of frequency arrays matching the length of qubit_ids."

        #Default res_frequencies to a span around each qubit's readout frequency.
        if res_frequencies is None:
            res_frequencies = [
                np.linspace(self._hal_QPU.get_qubit_obj(qid).ReadoutFrequency - res_freq_span / 2,
                            self._hal_QPU.get_qubit_obj(qid).ReadoutFrequency + res_freq_span / 2,
                            res_freq_pts)
                for qid in self._qubit_ids
            ]
        if len(self._qubit_ids) > 1:
            assert len(res_frequencies) == len(self._qubit_ids), \
                "Supply res_frequencies as a list of frequency arrays matching the length of qubit_ids."

        #Default var_flux to the first qubit's flux line if not supplied.
        if flux_var is None:
            print(f"Warning: No flux variable was explicitly given, so sweeping flux on {self._qubit_ids[0]}.")
            flux_var = VariablePropertyTransient('Flux', self._hal_QPU.get_qubit_obj(self._qubit_ids[0]),'FluxDC')
        self._flux_var = flux_var
        assert self._flux_var._prop == 'FluxDC', \
            "Supply a 'Flux_DC' variable as flux_var, i.e. stz.VariableProperty(f'fluxLineQ0', lab, lab.HAL('Q0'), 'FluxDC')."
        flux_qubit = self._flux_var._get_current_config()['ResList'][0][0]
        assert flux_qubit in self._qubit_ids, \
            f"Supply a 'Flux_DC' variable corresponding to one of the qubits being measured. Currently you supplied a flux variable for {flux_qubit}, which is not in {self._qubit_ids}."

        #Default flux_range to a span around the current FluxDC on the target qubit
        if flux_range is None:
            current_flux = self._hal_QPU.get_qubit_obj(self.qubit_ids[0]).FluxDC
            flux_range = np.linspace(current_flux - flux_span / 2, current_flux + flux_span / 2, flux_pts)
        self._flux_range = flux_range

        self._res_freq_range = res_frequencies
        self._qubit_freq_range = qubit_frequencies
        self._spectroscopy_power = kwargs.pop('spectroscopy_power', -25)
        self._spectroscopy_power_wide = kwargs.pop('spectroscopy_power_wide', -15)

        self._plot_fitted_res_freqs = kwargs.pop('plot_fitted_res_freqs', True)

        self._update_qubit = kwargs.pop('update_qubit_params', True)
        self._emulate = kwargs.pop('emulate', False)

        self._is_trough = kwargs.pop('is_trough', True)
        self._fit_type = kwargs.pop('res_fit_type', 'Full')
        assert self._fit_type in ["Default", "Fano", "Full"], "Choose res_fit_type as either 'Default', 'Fano' or 'Full'."
        self._dont_show_plot = kwargs.pop('dont_show_plot', False)
        self._dont_plot = kwargs.pop('dont_plot', False)
        if self._dont_plot or self._dont_show_plot:
            self._dont_plot = True
            self._dont_show_plot = True

        self._enable_ZI_log_messages = kwargs.pop('enable_ZI_log_messages', False)
        self._print_file_path = kwargs.pop('print_file_path', False)

        self._averages = kwargs.pop('measurement_averages', None)
        if self._averages is not None:
            if isinstance(self._averages, (int, float)):
                self._averages = [self._averages] * len(self._qubit_ids)

            assert len(self._averages) == len(self._qubit_ids), \
                "Supply measurement_averages as a single value or a list matching the length of qubit_ids."

        self._acq_hal_name = kwargs.pop('acquisition_hal', 'ZIacq')
        
        # Ramsey parameters
        self._ramsey_fast_detuning = kwargs.pop('ramsey_fast_detuning', 2e6)
        if 'ramsey_fast_times' in kwargs:
            self._ramsey_fast_times = kwargs.pop('ramsey_fast_times')
            assert not 'ramsey_fast_max' in kwargs, "Do not supply 'ramsey_fast_max' if supplying 'ramsey_fast_times'"
            assert not 'ramsey_fast_points' in kwargs, "Do not supply 'ramsey_fast_points' if supplying 'ramsey_fast_times'"
        else:
            max_fast_time = kwargs.pop('ramsey_fast_max', 2e-6)
            max_fast_points = kwargs.pop('ramsey_fast_points', 40)
            self._ramsey_fast_times = np.linspace(0,max_fast_time, max_fast_points)
        #
        self._ramsey_slow_detuning = kwargs.pop('ramsey_slow_detuning', 0.125e6)
        if 'ramsey_slow_times' in kwargs:
            self._ramsey_slow_times = kwargs.pop('ramsey_slow_times')
            assert not 'ramsey_slow_max' in kwargs, "Do not supply 'ramsey_slow_max' if supplying 'ramsey_slow_times'"
            assert not 'ramsey_slow_points' in kwargs, "Do not supply 'ramsey_slow_points' if supplying 'ramsey_slow_times'"
        else:
            max_slow_time = kwargs.pop('ramsey_slow_max', 60e-6)
            max_slow_points = kwargs.pop('ramsey_slow_points', 60)
            self._ramsey_slow_times = np.linspace(0,max_slow_time, max_slow_points)

        # T1 parameters
        if 't1_times' in kwargs:
            self._t1_times = kwargs.pop('t1_times')
            assert not 't1_max' in kwargs, "Do not supply 't1_max' if supplying 't1_times'"
            assert not 't1_points' in kwargs, "Do not supply 't1_points' if supplying 't1_times'"
        else:
            max_t1_time = kwargs.pop('t1_max', 100e-6)
            max_t1_points = kwargs.pop('t1_points', 40)
            self._t1_times = np.linspace(0,max_t1_time, max_t1_points)

    def run(self, lab):
        #Store original values so everything can be reset once the sweep is done
        original_flux = self._flux_var.Value
        original_drive_freqs = {qid: self._hal_QPU.get_qubit_obj(qid).DriveGE for qid in self._qubit_ids}
        original_readout_freqs = {qid: self._hal_QPU.get_qubit_obj(qid).ReadoutFrequency for qid in self._qubit_ids}
        original_drive_power = {qid: self._hal_QPU.get_qubit_obj(qid).DrivePower for qid in self._qubit_ids}

        #setup storage
        last_expR_path = {}
        last_expQ_path = {}
        readout_freqs_at_flux = {qid: [] for qid in self._qubit_ids}
        #
        rabi_amp_at_flux = {qid: [] for qid in self._qubit_ids} if self._do_rabi else ...
        t1_at_flux = {qid: [] for qid in self._qubit_ids} if self._measure_t1 else ...
        t2star_at_flux = {qid: [] for qid in self._qubit_ids} if self._measure_t2star else ...
        t2echo_at_flux = {qid: [] for qid in self._qubit_ids} if self._measure_t2echo else ...
        #
        last_expT1 = {} if self._measure_t1 else ...
        last_expT2star = {} if self._measure_t2star else ...
        last_expT2echo = {} if self._measure_t2echo else ...
        last_expR_pathabi = {} if self._do_rabi else ...

        lab.group_open(self._name)
        if not self._flux_range is None:
            #sweep over flux values
            for j, flux in enumerate(self._flux_var.array(self._flux_range)):
                print(f'({j+1}/{len(self._flux_range)}) Setting "{self._flux_var.Name}": {flux:.3f} V.')
                # sweep over qubits
                for i, (qid, res_freqs, qubit_freqs) in enumerate(zip(self._qubit_ids, self._res_freq_range, self._qubit_freq_range)):
                    if self._averages is not None:
                        lab.HAL(self._acq_hal_name).NumRepetitions = self._averages[i]
                        stz.ExperimentConfiguration(self._expt_config._name, lab, 0, [], self._acq_hal_name) # update averages
                    
                    # Resonator spectroscopy
                    expR = ExpZIRes(f'res_spec_{qid}', self._expt_config, self._hal_QPU, qid, frequencies=res_freqs, dont_plot=self._dont_plot, is_trough=self._is_trough, fit_type=self._fit_type, update_qubit_params=True)
                    lab.run_single(expR, disable_ZI_logging=not self._enable_ZI_log_messages, debug_skip_experiment=self._emulate)
                    last_expR_path[qid] = expR._file_path
                    readout_freqs_at_flux[qid].append(lab.HAL(qid).ReadoutFrequency)
                    
                    # Qubit spectroscopy
                    self._hal_QPU.get_qubit_obj(qid).DrivePower = self._spectroscopy_power_wide
                    expQ = ExpZIQubitSpec(f'qubit_spec_{qid}', self._expt_config, self._hal_QPU, qid, frequencies=qubit_freqs, is_trough=False, update=False)
                    lab.run_single(expQ, disable_ZI_logging=True)
                    last_expQ_path[qid] = expQ._file_path

                    # Coherence measurements (if enabled)
                    if self._do_rabi:
                        # Qubit spectroscopy (fine) 
                        self._hal_QPU.get_qubit_obj(qid).DrivePower = self._spectroscopy_power
                        exp = ExpZIQubitSpec(f'qubit_spec_fine_{qid}', self._expt_config, self._hal_QPU, qid, frequencies=np.linspace(-15e6, 15e6, 301) + lab.HAL(qid).DriveGE, is_trough=False, update=True)
                        lab.run_single(exp, disable_ZI_logging=True)

                        # Rabi
                        self._hal_QPU.get_qubit_obj(qid).DrivePower = 10
                        exp = ExpZIRabi(f'rabi_{qid}', self._expt_config, self._hal_QPU, [qid], amplitudes=[np.linspace(0,1,21)], transition='ge', update=True, ZI_plot=False, dont_show_plot=self._dont_plot, use_cal_traces=False)
                        lab.run_single(exp)
                        #
                        last_expR_pathabi[qid] = exp
                        rabi_amp_at_flux[qid].append(lab.HAL(qid).DriveGEAmplitudeX)
                    if self._measure_t2star:
                        exp = ExpZIRamsey(f'ramsey_fast_{qid}', self._expt_config, self._hal_QPU, [qid], delays=[self._ramsey_fast_times], detunings=[self._ramsey_fast_detuning], transition='ge', cal_states='ge', ZI_plot=False, dont_show_plot=self._dont_plot)
                        lab.run_single(exp, disable_ZI_logging=not self._enable_ZI_log_messages)
                        exp.update_qubits()
                        #
                        exp = ExpZIRamsey(f'ramsey_slow_{qid}', self._expt_config, self._hal_QPU, [qid], delays=[self._ramsey_slow_times], detunings=[self._ramsey_slow_detuning], transition='ge', cal_states='ge', ZI_plot=False, dont_show_plot=self._dont_plot)
                        lab.run_single(exp, disable_ZI_logging=not self._enable_ZI_log_messages)
                        exp.update_qubits(t2_only=True)
                        #
                        last_expT2star[qid] = exp
                        t2star_at_flux[qid].append(lab.HAL(qid).T2GE_star)
                    if self._measure_t1:
                        exp = ExpZIT1(f'T1_{qid}', self._expt_config, self._hal_QPU, [qid], delays=[self._t1_times], transition='ge', cal_states='ge', ZI_plot=False, dont_show_plot=self._dont_plot)
                        lab.run_single(exp, disable_ZI_logging=not self._enable_ZI_log_messages)
                        exp.update_qubits()
                        #
                        last_expT1[qid] = exp
                        t1_at_flux[qid].append(lab.HAL(qid).T1GE)
                    if self._measure_t2echo:
                        exp = ExpZIqubit(f'T2_echo_{qid}', self._expt_config, echo, self._hal_QPU, [qid], delays=[self._ramsey_slow_times], ZI_plot=not self._dont_plot, update=True)
                        lab.run_single(exp, disable_ZI_logging=not self._enable_ZI_log_messages)
                        #
                        last_expT2echo[qid] = exp
                        t2echo_at_flux[qid].append(lab.HAL(qid).T2GE)
                    if self._do_rabi:
                        self._hal_QPU.get_qubit_obj(qid).DrivePower = original_drive_power[qid]
        lab.group_close()

        #Restore flux, qubit drive frequency and resonator readout frequency to their original values
        # NOTE that coherence values are NOT restored
        self._hal_QPU.get_qubit_obj(self._qubit_ids[0]).FluxDC = original_flux
        for qid in self._qubit_ids:
            self._hal_QPU.get_qubit_obj(qid).DriveGE = original_drive_freqs[qid]
            self._hal_QPU.get_qubit_obj(qid).ReadoutFrequency = original_readout_freqs[qid]

        qubit_data = {}
        for qid in self._qubit_ids:
            expQ = last_expQ_path[qid]
            expR = last_expR_path[qid]

            dataQ = FileIODirectory(expQ + f'{qid}.h5')
            dataR = FileIODirectory(expR + f'{qid}.h5')

            arrQ = dataQ.get_numpy_array()
            freq_valsQ = dataQ.param_vals[1]
            fluxes = dataQ.param_vals[0]
            amplQ = np.sqrt(arrQ[:,:,0]**2 + arrQ[:,:,1]**2)
            row_means = np.nanmean(amplQ, axis=1)
            amplQ_corrected = (amplQ.T - row_means).T

            arrR = dataR.get_numpy_array()
            freq_valsR = dataR.param_vals[1]
            amplR = np.sqrt(arrR[:,:,0]**2 + arrR[:,:,1]**2)
            row_means = np.nanmean(amplR, axis=1)
            amplR_corrected = (amplR.T - row_means).T

            qubit_data[qid] = {
                'freq_valsQ': freq_valsQ,
                'amplQ_corrected': amplQ_corrected,
                'freq_valsR': freq_valsR,
                'amplR_corrected': amplR_corrected,
                'readout_freqs': readout_freqs_at_flux[qid],
                'parent': str(Path(expQ).parent),
                'flux_vals': fluxes
            }

            self._plot_overview(qid, qubit_data[qid])
            self._plot_qubit_flux_spec(qid, qubit_data[qid])

            # plot coherences etc.
            if self._do_rabi:
                coherence_data = {}
                coherence_data['RabiAmpX'] = rabi_amp_at_flux[qid] if self._do_rabi else ...
                coherence_data['T1'] = t1_at_flux[qid] if self._measure_t1 else ...
                coherence_data['T2star'] = t2star_at_flux[qid] if self._measure_t2star else ...
                coherence_data['T2echo'] = t2echo_at_flux[qid] if self._measure_t2echo else ...
                #
                self._plot_coherences(coherence_data, qubit_data, qid, str(Path(expQ).parent))

        if len(self._qubit_ids) > 1:
            self._plot_multi_qubit_comparison(qubit_data)

        if self._print_file_path:
            print(r"File: '{}'".format(qubit_data[self._qubit_ids[0]]['parent']))
    
    def _plot_coherences(self, coherence_data: dict, qubit_data: dict, qid: str, parent: str):
        filt_size = min(5, int(len(self._flux_range) * 0.04))
        filt_size = max(1, filt_size)
        if filt_size % 2 == 0:
            filt_size -= 1
        #
        num_rows = len(coherence_data.keys())
        fig, axes = plt.subplots(nrows=num_rows, sharex=True, figsize=(14, 3*num_rows))
        for i, key in enumerate(coherence_data.keys()):
            smoothed = median_filter(coherence_data[key], size=filt_size)
            axes[i].plot(self._flux_range, coherence_data[key], 'kx')
            axes[i].plot(self._flux_range, smoothed, color='red')
            axes[i].set_title(key)
            axes[i].axvline(x=self._hal_QPU.get_qubit_obj(qid).FluxDC, color='red', linestyle='--', linewidth=0.5, label=f'Sweet spot ({self._hal_QPU.get_qubit_obj(qid).FluxDC:.2f} V)')
            if key == 'RabiAmpX':
                axes[i].set_ylabel("Amplitude (a.u.)")
            else:
                axes[i].set_ylabel("Coherence (s)")
            #
            cmin, cmax = np.min(smoothed), np.max(smoothed)
            crange = cmax - cmin
            axes[i].set_ylim(cmin-(0.1*crange), cmax+(0.1*crange))
        axes[-1].set_xlabel('FluxDC (V)')
        axes[0].legend()
        fig.suptitle(f"{qid}: Coherences")
        fig.tight_layout()
        fig.savefig(parent + f'/Coherences_{qid}.png')
        if self._dont_show_plot:
            plt.close(fig)
        #
        # spectroscopy + coherences fig
        wr = np.full(num_rows, 1)
        widths = np.r_[3, wr]
        fig = plt.figure(figsize=(14, 5))
        fig.suptitle(f"{qid} coherences versus flux", fontsize=16)
        gs = GridSpec(1, 1+num_rows, width_ratios=list(widths), figure=fig)
        # plot qubit spec on the left subplot
        ax_spec = fig.add_subplot(gs[0,0])
        data = qubit_data[qid]
        ax_spec.pcolor(data['freq_valsQ'], data['flux_vals'], data['amplQ_corrected'])
        ax_spec.yaxis.grid(True, color='white', alpha=0.3, linewidth=0.8)
        ax_spec.set_xlabel('Frequency (Hz)')
        ax_spec.set_ylabel(r'$V_\phi$ (V)')
        ax_spec.axhline(y=self._hal_QPU.get_qubit_obj(qid).FluxDC, color='red', linestyle='--', linewidth=0.5, label=f'Sweet spot ({self._hal_QPU.get_qubit_obj(qid).FluxDC:.2f} V)')
        # plot coherences on the right subplots
        axes_right = [fig.add_subplot(gs[0, i+1]) for i in range(num_rows)]
        for i, (ax, key) in enumerate(zip(axes_right, coherence_data)):
            smoothed = median_filter(coherence_data[key], size=filt_size)
            ax.plot(coherence_data[key], data['flux_vals'], 'kx')
            ax.plot(smoothed, data['flux_vals'], color='red')
            if i == 0:
                ax.set_xlabel('Amplitude (a.u.)')
            else:
                ax.set_xlabel("Coherence (s)")
            ax.set_title(key)
            ax.set_yticks([])
            cmin, cmax = np.min(smoothed), np.max(smoothed)
            crange = cmax - cmin
            axes[i].set_xlim(cmin-(0.1*crange), cmax+(0.1*crange))
            ax.yaxis.grid(True, color='black', alpha=0.3, linewidth=0.8)
            ax.axhline(y=self._hal_QPU.get_qubit_obj(qid).FluxDC, color='red', linestyle='--', linewidth=0.5, label=f'Sweet spot ({self._hal_QPU.get_qubit_obj(qid).FluxDC:.2f} V)')
        fig.tight_layout()
        fig.savefig(parent + f'/CoherenceFluxOverview_{qid}.png')
        if self._dont_show_plot:
            plt.close(fig)

    def _get_linescan_indices(self):
        n = len(self._flux_range)
        chunk = n / 3
        flux_indices = [int(chunk * i + chunk / 2) for i in range(3)]
        if self._flux_range[0] < self._flux_range[-1]:
            flux_indices = flux_indices[::-1]
        return flux_indices

    def _plot_overview(self, qid: str, data):
        fig, axes = plt.subplots(ncols=2, sharey=True, figsize=(14,5))
        fig.suptitle(f"{qid} flux sweep", fontsize=16)
        axes[0].pcolor(data['freq_valsQ'], data['flux_vals'], data['amplQ_corrected'])
        axes[0].set_title(f'Qubit spectroscopy ({self._hal_QPU.get_qubit_obj(qid).DrivePower} dBm drive)')
        axes[0].set_ylabel('Flux (V)')
        axes[1].pcolor(data['freq_valsR'], data['flux_vals'], data['amplR_corrected'])
        axes[1].set_title(f'Resonator spectroscopy ($f_r={self._hal_QPU.get_qubit_obj(qid).ReadoutFrequency*1e-9:.4f}$ GHz)')
        #
        if self._plot_fitted_res_freqs:
            axes[1].plot(data['readout_freqs'], data['flux_vals'], 'wo', markersize=2, alpha=0.7, label="Fitted frequencies")
        axes[1].legend()
        #
        for ax in axes:
            ax.set_xlabel('Frequency (Hz)')
            ax.yaxis.grid(True, color='white', alpha=0.3, linewidth=0.8)
        fig.tight_layout()
        fig.savefig(data['parent'] + f'/Overview_{qid}.png')
        if self._dont_show_plot:
            plt.close(fig)

    def _plot_qubit_flux_spec(self, qid, data):
        fig = plt.figure(figsize=(14, 5))
        gs = GridSpec(3, 2, width_ratios=[2, 1], figure=fig)
        fig.suptitle(f"{qid} qubit spectroscopy ({self._spectroscopy_power_wide} dBm drive)", fontsize=16)
        ax_main = fig.add_subplot(gs[:, 0])
        ax_main.pcolor(data['freq_valsQ'], data['flux_vals'], data['amplQ_corrected'])
        ax_main.set_title(f"Flux sweep")
        ax_main.set_ylabel('Flux (V)')
        ax_main.set_xlabel('Frequency (Hz)')
        #
        flux_indices = self._get_linescan_indices()
        axes_right = [fig.add_subplot(gs[i, 1]) for i in range(3)]
        axes_right[0].set_title('Linescans')
        for ax, idx in zip(axes_right, flux_indices):
            flux_val = data['flux_vals'][idx]
            ax.plot(data['freq_valsQ'], data['amplQ_corrected'][idx, :], linewidth=1.0, label=f"Flux = {flux_val:.4g} V")
            ax.legend(loc='lower right')
            ax.set_xlabel('Frequency (Hz)')
            ax.set_ylabel('Amplitude')
            ax.xaxis.grid(True, color='black', alpha=0.3, linewidth=0.8)
            ax_main.axhline(flux_val, color='white', linestyle='--', linewidth=1, alpha=0.7)
        for ax in axes_right[:-1]:
            plt.setp(ax.get_xticklabels(), visible=False)
            ax.set_xlabel('')
        fig.tight_layout()
        fig.savefig(data['parent'] + f'/QubitFluxSpec_{qid}.png')
        if self._dont_show_plot:
            plt.close(fig)

    def _plot_multi_qubit_comparison(self, qubit_data):
        n_qubits = len(self._qubit_ids)
        fig, axes = plt.subplots(ncols=n_qubits, sharey=True, figsize=(7 * n_qubits, 5))
        fig.suptitle("Qubit spectroscopy comparison", fontsize=16)
        if n_qubits == 1:
            axes = [axes]
        for ax, qid in zip(axes, self._qubit_ids):
            data = qubit_data[qid]
            ax.pcolor(data['freq_valsQ'], data['flux_vals'], data['amplQ_corrected'])
            ax.set_title(f"{qid} ({self._spectroscopy_power_wide} dBm drive)")
            ax.set_xlabel('Frequency (Hz)')
            ax.yaxis.grid(True, color='white', alpha=0.3, linewidth=0.8)
            ax.xaxis.grid(True, color='white', alpha=0.3, linewidth=0.8)
        axes[0].set_ylabel('Flux (V)')
        fig.tight_layout()
        parent = qubit_data[self._qubit_ids[0]]['parent']
        fig.savefig(parent + '/QubitSpecComparison.png')
        if self._dont_show_plot:
            plt.close(fig)
    
