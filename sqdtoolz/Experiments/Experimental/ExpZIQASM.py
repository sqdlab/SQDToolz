import numpy as np
from sqdtoolz.Experiments.Experimental.ExpZIqubit import ExpZIqubit
from sqdtoolz.Variable import VariablePropertyTransient
from sqdtoolz.HAL.WaveformGeneric import *
from sqdtoolz.HAL.WaveformSegments import *
from sqdtoolz.Utilities.DataFitting import *
from sqdtoolz.Experiments.Experimental.ExpCalibGE import *
from sqdtoolz.Utilities.QubitGates import QubitGatesBase
import json
from sqdtoolz.Experiments.Experimental.ZI import oqasm_scheduled_qubits
from sqdtoolz.Utilities.QubitGates import QubitGatesBase
from sqdtoolz.Utilities.OpenQASM.ParserOpenQASM import ParserOpenQASM
from sqdtoolz.Utilities.OpenQASM.ScheduleParametersSoftQPUZI import ScheduleParametersSoftQPUZI
from sqdtoolz.Utilities.Miscellaneous import Miscellaneous
import os
from pathlib import Path
import shutil

class ExpZIQASM(ExpZIqubit):   
    def __init__(self, name, expt_config, hal_QPU, qubit_ids, qasm_file_path = '', **kwargs):
        """
        NOTE: The physical qubit identifiers $0,$1,$2... in OpenPulse are mapped to the qubit_ids!
        """
        self._qubit_datasets = qubit_ids

        self._hal_QPU = hal_QPU

        self._dont_show_plot = kwargs.pop('dont_show_plot', False)
        assert (not 'update' in kwargs) or ('update' in kwargs and not kwargs['update']), "Don't set 'update=True'. The updates shall be done by calling update_qubit after running the experiment."
        kwargs['update'] = False

        kwargs['coordinate_system'] = kwargs.get('coordinate_system', 'RH')
        assert kwargs['coordinate_system'] in ['LH', 'RH'], "The 'coordinate_system' must be either LH or RH for left/right handed."

        #Figure out how many free RF readout tones are present
        tempQ = self._hal_QPU.get_qubit_obj(qubit_ids[0])
        avail_shfqcs = tempQ._instr_zi.get_shfqcs()
        taken_shfqcs = {x:0 for x in avail_shfqcs}
        shfqc_LOs = {}
        for cur_qubit in qubit_ids:
            cur_qubit_obj = self._hal_QPU.get_qubit_obj(cur_qubit)
            cur_shfqc = cur_qubit_obj._zi_instr_phys_measure[0]
            taken_shfqcs[cur_shfqc] += 1
            if cur_shfqc in shfqc_LOs:
                assert shfqc_LOs[cur_shfqc] == cur_qubit_obj.ReadoutLO, "The feedline Readout LOs on multiplexed qubits must all be the same."
            shfqc_LOs[cur_shfqc] = cur_qubit_obj.ReadoutLO
        kwargs['avail_aux_lines'] = tempQ._instr_zi.get_free_aux_readout_lines(taken_shfqcs)
        for cur_aux_line in kwargs['avail_aux_lines']:
            cur_shfqc = kwargs['avail_aux_lines'][cur_aux_line]['shfqc']
            if cur_shfqc in shfqc_LOs:
                kwargs['avail_aux_lines'][cur_aux_line]['f_LO'] = shfqc_LOs[cur_shfqc]

        assert (qasm_file_path!='') ^ (('qasm_string' in kwargs) and kwargs['qasm_string'] != ''), "Either supply the path to the QASM file ('qasm_file_path') or provide it as a string via the 'qasm_string' parameter."
        main_qasm = kwargs.pop('qasm_string', '')
        if main_qasm != '':
            self._poqasm = ParserOpenQASM(qasm_file_path, kwargs.pop('source_dirs', []), measure_label='QMEAS', total_physical_qubits=len(qubit_ids), main_qasm=main_qasm)
        else:
            self._poqasm = ParserOpenQASM(qasm_file_path, kwargs.pop('source_dirs', []), measure_label='QMEAS', total_physical_qubits=len(qubit_ids))
        self._final_qreg_phys_mapping = self._poqasm._qreg_phys_mapping #Copy over the default qreg to physical qubit mapping

        self._qregs = self._poqasm.get_qubit_registers()
        num_qasm_qubits = len(self._qregs)
        assert num_qasm_qubits <= len(qubit_ids), f"The QASM script needs {num_qasm_qubits} while only {len(qubit_ids)} qubits have been specified."

        self._num_repeat = kwargs.get('num_repeat', 1)
        
        super().__init__(name, expt_config, oqasm_scheduled_qubits, hal_QPU, qubit_ids, **kwargs)

    def get_qubit_regs(self):
        return self._poqasm.get_qubit_registers()

    def set_qubit_reg_to_ZI_mappings(self, mapping:dict):
        """
        Given as key-value pairs where key is a key from get_qubit_regs and value is the name (only string-based name allowed here) of the ZI-Qubit object...
        """
        num_qasm_qubits = len(self._qregs)
        assert num_qasm_qubits == len(mapping), f"The QASM script has {num_qasm_qubits} qubits that need to be mapped onto the hardware, the provided mapping specifies {len(mapping)} qubits."
        
        leQubitNames = [self._hal_QPU.get_qubit_obj(x).Name for x in self._qubit_ids] #Still allowing integer/string-based indexing on the qubit_ids...
        leQregs = self._poqasm.get_qubit_registers()

        self._final_qreg_phys_mapping = {}
        for m,cur_qubit_reg in enumerate(leQregs):
            assert cur_qubit_reg in mapping, f"The qubit register {cur_qubit_reg} not present in the supplied mapping."
            assert mapping[cur_qubit_reg] in leQubitNames, f"Qubit by name {mapping[cur_qubit_reg]} does not exist in the qubits supplied in qubit_ids when initialising ExpZIQASM..."
            cur_phys_index = leQubitNames.index( mapping[cur_qubit_reg] )
            self._final_qreg_phys_mapping[cur_qubit_reg] = cur_phys_index
        self._poqasm.set_qreg_physical_mapping(self._final_qreg_phys_mapping)

    def _run(self, file_path, sweep_vars=[], **kwargs):
        self._poqasm.perform_parsing()

        leQubitNames = [self._hal_QPU.get_qubit_obj(x).Name for x in self._qubit_ids] #Still allowing integer/string-based indexing on the qubit_ids...

        qasm_qubit_params = ScheduleParametersSoftQPUZI(self._hal_QPU,{m:leQubitNames[m] for m in range(len(leQubitNames))})
        #
        self._leSchedule = self._poqasm.create_schedule(qasm_qubit_params, flatten_blocks=True)

        leTable = self._poqasm.tabulate_schedule(self._leSchedule, qasm_qubit_params)
        self._leTable = leTable
        # for m in range(len(self._leScheduleBlocks['commands'])):
        repetition_time = self._poqasm.plot_schedule(self._leSchedule, qasm_qubit_params, file_path + 'compiled_qasm_schedule.html')

        self._poqasm.check_ZI_compatibility(self._leSchedule, qasm_qubit_params, **kwargs)

        kwargs['raw_pulse_sheet_duration'] = min(repetition_time*3.5, kwargs.get('raw_pulse_sheet_duration', 1e-3))

        #Store the script and the register/measurement mappings
        self._poqasm.save_main_script(file_path + 'main.qasm')
        json_data = {
            'declaredregs': self._poqasm._cregs,
            'measuremaps': [{'creg':x[0], 'cindex':x[1], 'measureid':self._leSchedule['meas_store_ids'][x][0], 'qubit':leQubitNames[self._leSchedule['meas_store_ids'][x][1]]} for x in self._leSchedule['meas_store_ids']]
            }
        with open(file_path + 'measurement_mapping.json', 'w') as f:
            json.dump(json_data, f, indent=4)

        #Because the output heavily depends on how the shaping of the measurement parameters, force the ACQ parameters to not be DEFAULT here...
        if 'override_ACQ_params' in kwargs:
            if 'AcquisitionMode' in kwargs['override_ACQ_params']:
                if not (kwargs['override_ACQ_params']['AcquisitionMode'] in ['DISCRIMINATION', 'INTEGRATION', 'RAW']):
                    kwargs['override_ACQ_params']['AcquisitionMode'] = 'DISCRIMINATION'
            else:
                kwargs['override_ACQ_params']['AcquisitionMode'] = 'DISCRIMINATION'
            #####
            if 'AveragingOrder' in kwargs['override_ACQ_params']:
                if kwargs['override_ACQ_params']['AveragingOrder'] == 'DEFAULT':
                    kwargs['override_ACQ_params']['AveragingOrder'] = 'SweepBeforeAverage'
            else:
                kwargs['override_ACQ_params']['AveragingOrder'] = 'SweepBeforeAverage'
            #####
            if 'NumRepetitions' in kwargs['override_ACQ_params']:
                numRepetitions = kwargs['override_ACQ_params']['NumRepetitions']
            else:
                numRepetitions = self._expt_config._hal_ACQ.NumRepetitions
        else:
            kwargs['override_ACQ_params'] = {'AcquisitionMode':'DISCRIMINATION', 'AveragingOrder':'SweepBeforeAverage'}
            numRepetitions = self._expt_config._hal_ACQ.NumRepetitions

        #Calculating time-stamp parameters
        #Real repetition time aligns to the measurement timing grid to ensure remaining repetitions align to timing grid...
        minRepTime = np.max(leTable['end_time'])
        realRepTime = minRepTime / 8e-9
        if realRepTime - int(realRepTime) < 1e-12:
            realRepTime = float(minRepTime)
        else:
            realRepTime = float(np.ceil(realRepTime) * 8e-9)
        #
        df = leTable[leTable['operation'] == 'M']
        timing_dicts = dict(zip(df['angle'], df['end_time']))
        for cur_meas in timing_dicts:
            timing_dicts[cur_meas] = timing_dicts[cur_meas] + realRepTime*np.arange(numRepetitions)
            if self._num_repeat > 1:
                #Use numpy broadcasting to create the new axis with the chunk times (#reps x rep_time) as offsets
                timing_dicts[cur_meas] = timing_dicts[cur_meas] + (numRepetitions*realRepTime*np.arange(self._num_repeat))[:,None]
                #Because the loop is inside the rt_loop...
                timing_dicts[cur_meas] = timing_dicts[cur_meas].T
        #TODO: Support IQ and RAW time-stamps as well...
        if kwargs['override_ACQ_params'] == 'DISCRIMINATION':
            kwargs['time_stamps'] = timing_dicts

        self._args['openqasm_schedule'] = self._leSchedule
        leData = super()._run(file_path, sweep_vars, **kwargs)
        leData.release()
        leData = None

        acq_type = self._expt_config._hal_ACQ.AcquisitionMode
        avg_type = self._expt_config._hal_ACQ.AveragingOrder
        with open(file_path + 'measurement_params.json', 'w') as f:
            json.dump({'acq_type':acq_type,
                       'avg_type':avg_type,
                       'NumRepetitions':numRepetitions,
                       'Sweeps':[(x[0].Name, x[1].size) for x in sweep_vars],
                       'RepetitionTime':realRepTime,
                       'InnerHardwareSweep':self._num_repeat
                       }, f)
        self.qasm_output = {}
        for cur_meas_output in self._leSchedule['meas_store_ids']:
            cur_fileioread = self.retrieve_last_aux_dataset(self._leSchedule['meas_store_ids'][cur_meas_output][0])
            arr = cur_fileioread.get_numpy_array()
            if acq_type == 'DISCRIMINATION' and avg_type == 'SweepBeforeAverage':
                self.qasm_output[cur_meas_output] = float(arr[0])
            else: #For RAW or INTEGRATION, all values matter...
                self.qasm_output[cur_meas_output] = 0
        self.close_all_read_files()

    def _post_process(self, data):
        os.remove(self._file_path+'data.h5')
        dest_folder = Path(self._file_path+"data")
        dest_folder.mkdir(exist_ok=True)
        # Find all .h5 files in the current directory and move them
        for file_path in Path(self._file_path).glob("*.h5"):
            # Skip if it is a directory matching the pattern
            if file_path.is_file():
                dest_path = dest_folder / file_path.name
                shutil.move(str(file_path), str(dest_path))
