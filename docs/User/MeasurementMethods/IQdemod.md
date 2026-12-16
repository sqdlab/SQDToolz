# IQ demodulation

An RF qubit measurement involves:

- Sending in a RF frequency tone $\cos(\omega t)$
- On interacting with the device, it comes out as an RF tone with its amplitude and phase modified: $A\cos(\omega t+\varphi)$
- The goal is to find $A$ and $\varphi$

Note that the amplitude $A$ and phase $\varphi$ of the received signal can be time-varying over the course of the measurement. Now if the ADC used for digital acquisition can sample faster than $2\omega$, then one may directly acquire and analyse the signal. However, this is typically untenable with frequencies ranging several GHz. The idea is to downconvert the signal to a lower frequency first. This document will highlight the extraction of $A$ and $\varphi$ using IQ demodulation methods.

## IQ demodulation (Homodyne)

In this method, **two ADC input ports are required**.

![My Diagram3](IQdemodBasic.drawio.png)

The idea is to first multiply the input RF signal with a cosine and a sine. The resulting in a sum and difference where the difference cancels out the time-varying $\omega t$ term. The multiplication of sine and cosine occurs via the aid of an IQ-Mixer where its LO (local-oscillator) matches the frequency of the received signal.

> [!NOTE]
> The operation of an IQ-Mixer is conventionally implemented via a diode presenting nonlinearity for multiplication. Modern higher-bandwidth IQ-Mixers use MOSFETs that switch the RF signal either in-phase or out-of-phase (so-called 'switching mixers').

> [!NOTE]
> The $I$ and $Q$ (in-phase and quadrature-phase) values encode $A$ and $\varphi$ via $A=|I+jQ|$ and $\varphi=\arg(I+jQ)$.


Lowpass filters are used to rid the time-varying terms to leave with just the $I$ and $Q$ terms. Typically the digital signal processing just involves an integration step to average the $I$ and $Q$ values. Note that the bandwidth of the signal before integration is limited by the filter cut-off frequency which is typically chosen to be below $\omega$ to cancel out both the $2\omega$ terms and $\omega$ terms caused by input offsets $k$.

## IQ demodulation (Heterodyne)

By trading off complexity in the digital signal processing (i.e. not just integration), one can reduce the acquisition to just a single digital input. The idea is to use a normal mixer but with an offset LO frequency at $\omega+\delta$. This successfully downconverts the signal (after lowpass-filtering) to a lower frequency $\delta$ that can be directly sampled by the ADC. Note that since there needs to be a separate frequency source at $\omega+\delta$, this method requires a separate frequency in addition to the frequency source used to send in the RF tone to the device when performing readout.

![My Diagram3](IQdemodSingle.drawio.png)

> [!NOTE]
> Although a normal mixer can be used, an IQ-Mixer can also be used if one simply ground-terminates the $Q$ channel and just uses the $I$ channel output.

Now either via CPU/GPU post-processing or using an onboard FPGA, digital signal processing is performed on the downconverted signal $A\cos(\delta t-\varphi)$ to extract $A$ and $\varphi$. The idea is to digitally perform the analogue signal processing shown in the previous method. That is:

- First multiply the input signal by $2\cos(\delta t)$ and $2\sin(\delta t)$ to get $A\cos(\varphi)+A\cos(2\delta t-\varphi)$ and $A\sin(\varphi)+A\sin(2\delta t-\varphi)$ respectively.
- Lowpass filter the signal (usually well below $\delta/2$) using an FIR or IIR filter to get $I\equiv A\cos(\varphi)$ and $Q\equiv A\sin(\varphi)$ respectively.

Now one may perform integration over the length of the measured signal to get average $I$ and $Q$ values.

## Summary

The tradeoffs are listed in the table below:

| Parameter              | Homodyne | Heterodyne                        |
|:-----------------------|:---------|:----------------------------------|
| Num. Microwave Sources | 1        | 2                                 |
| Mixer Type             | IQ-Mixer | Normal Mixer                      |
| Num. ADC Inputs        | 2        | 1                                 |
| Required DSP           | Simple   | Complex (Digital IQ Demodulation) |
