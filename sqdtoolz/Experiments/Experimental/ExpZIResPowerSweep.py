from sqdtoolz.Experiments.Experimental.ExpZIqubit import ExpZIqubit
from laboneq_applications.experiments import resonator_spectroscopy
from sqdtoolz.Variable import VariablePropertyTransient
import numpy as np
import matplotlib.pyplot as plt
import scipy.interpolate
import scipy.optimize
from sqdtoolz.Utilities.DataFitting import DFitPeakLorentzian
from sqdtoolz.Utilities.ResonatorTools import ResonatorPowerSweep

class ExpZIResPowerSweep(ExpZIqubit):
    def __init__(self, name, expt_config, hal_QPU, qubit_id, frequencies, **kwargs):
        assert isinstance(qubit_id, str), "Supply qubit_id as the solitary string ID here (i.e. not a list)."
        self._qubit_id = qubit_id

        self._amplitude_range = kwargs.pop('amplitude_range', np.linspace(0.001, 0.9, 20))

        self._dont_show_plot = kwargs.pop('dont_show_plot', False)
        self._plot_inidividual = kwargs.pop('plot_individual', False)

        self._is_trough = kwargs.pop('is_trough', True)
        self._dont_plot = kwargs.pop('dont_plot', False)
        self._frequencies = frequencies
        self._hal_QPU = hal_QPU
        self._fit_type = kwargs.pop('fit_type', "default")
        assert self._fit_type.lower() in ['default', 'full', 'circlefit'], "'fit_type' should be 'default' or 'full'."

        kwargs['frequencies'] = frequencies
        super().__init__(name, expt_config, resonator_spectroscopy, hal_QPU, [qubit_id], **kwargs)
    
    def _run(self, file_path, sweep_vars=[], **kwargs):
        var_ampl = VariablePropertyTransient('Amplitude', self._hal_QPU.get_qubit_obj(self._qubit_id),'ReadoutAmplitude')
        super()._run(file_path, sweep_vars=[(var_ampl, self._amplitude_range)], **kwargs)

    def _post_process(self, data):
        leData = self.retrieve_last_dataset(self._qubit_id)
        ampl_vals,freq_vals = leData.param_vals
        arr = leData.get_numpy_array()

        res_freqs = []
        kappas = []
        qis = []
        qcs = []
        qls = []
        n_phs = []
        fitted_data = {}

        ampl = np.sqrt(arr[:,:,0]**2 + arr[:,:,1]**2)
        i_vals = arr[:,:,0]
        q_vals = arr[:,:,1]

        if self._fit_type.lower() == 'default':

            is_trough = self._is_trough

            dfit = DFitPeakLorentzian()
            for cur_slice in ampl:
                dpkt = dfit.get_fitted_plot(freq_vals, cur_slice, dip=is_trough, dontplot=True)
                res_freqs.append(dpkt['centre'])
            res_freqs = np.array(res_freqs)
            #
            fitted_data = {'raw_fit_freqs': res_freqs}

        elif self._fit_type.lower() == 'full' or self._fit_type.lower() == 'default':
            for cur_i, cur_q, cur_amp in zip(i_vals, q_vals, self._amplitude_range):
                if self._hal_QPU.get_qubit_obj(self._qubit_id).ReadoutLineAttenuation_dB:
                    atten = self._hal_QPU.get_qubit_obj(self._qubit_id).ReadoutLineAttenuation_dB
                    readout_pwr = self._hal_QPU.get_qubit_obj(self._qubit_id).ReadoutPower + 20*np.log10(cur_amp)
                    dpkt = ResonatorPowerSweep.single_circlefit(freq_vals, cur_i, cur_q, power_dBm=atten + readout_pwr, dont_plot=not self._plot_inidividual)
                else:
                    dpkt = ResonatorPowerSweep.single_circlefit(freq_vals, cur_i, cur_q, power_dBm=-100, dont_plot=not self._plot_inidividual)

                cur_qubit = self._hal_QPU.get_qubit_obj(self._qubit_id)
                if dpkt and dpkt['fr']:
                    res_freqs.append(dpkt['fr'])
                    qis.append(dpkt['Qi_dia_corr'])
                    qcs.append(dpkt['Qc_dia_corr'])
                    qls.append(dpkt['Ql'])
                    n_phs.append(dpkt['n_ph'])
                    kappas.append(dpkt['fr'] / dpkt['Qc_dia_corr'])
            
            fitted_data = {'raw_fit_freqs': res_freqs, 'qis': qis, 'qcs': qcs, 'qls': qls, 'kappas': kappas, 'n_phs': n_phs}

        if not self._dont_plot and self._fit_type.lower()=='default':
            fig, ax = plt.subplots(1); fig.set_figwidth(15)
            ExpZIResPowerSweep.plot_fitted_results(ax, self._hal_QPU, self._qubit_id, freq_vals, ampl_vals, ampl, fitted_data)
            if not self._dont_show_plot:
                fig.show()
            else:
                plt.close(fig)
            fig.savefig(self._file_path + 'fitted_plot.png')
        elif not self._dont_plot and (self._fit_type.lower() == 'full' or self._fit_type.lower() == 'default'):
            fig, (ax1, ax2) = plt.subplots(ncols=2); fig.set_figwidth(15)
            ExpZIResPowerSweep.plot_fitted_results(ax1, self._hal_QPU, self._qubit_id, freq_vals, ampl_vals, ampl, fitted_data)
            if all(a <= b for a, b in zip(fitted_data['n_phs'], fitted_data['n_phs'][1:])):
                ax2.plot(fitted_data['n_phs'], fitted_data['qis'])
                ax2.set_xlabel('Photon number')
                ax2.loglog()
            else:
                ax2.plot(self._amplitude_range, fitted_data['qis'])
                ax2.set_xlabel('Readout Amplitude')
            ax2.set_ylabel(r'$Q_i$')
            ax2.set_title(r'Power-dependent $Q_i$')
            if not self._dont_show_plot:
                fig.show()
            else:
                plt.close(fig)
            fig.savefig(self._file_path + 'fitted_plot.png')
    
    @staticmethod
    def plot_fitted_results(ax, hal_QPU, qubit_id, freq_vals, ampl_vals, ampl, fitted_data):
        row_means = np.nanmean(ampl, axis=1)
        ampl_corrected = (ampl.T - row_means).T
        ax.pcolor(freq_vals, ampl_vals, ampl_corrected)
        if len(fitted_data['raw_fit_freqs']) == len(ampl_vals):
            ax.plot(fitted_data['raw_fit_freqs'], ampl_vals, 'wo')
        ax.set_title(f"{qubit_id} resonator power sweep at {hal_QPU.get_qubit_obj(qubit_id).ReadoutPower} dBm")
        ax.set_xlabel('Frequency (Hz)')
        ax.set_ylabel('Readout amplitude')