/**
 * Universal In-Browser Webcam & Barcode/QR Camera Scanner
 * Government College of Engineering, Kolhapur Library Management System
 * Camera-only live scanning with multi-camera selector and auto-fill.
 */

(() => {
    'use strict';

    // Crisp library scanner beep using Web Audio API
    const playBeep = () => {
        try {
            const AudioCtx = window.AudioContext || window.webkitAudioContext;
            if (!AudioCtx) return;
            const ctx = new AudioCtx();
            if (ctx.state === 'suspended') {
                ctx.resume();
            }
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.type = 'sine';
            osc.frequency.setValueAtTime(880, ctx.currentTime);
            gain.gain.setValueAtTime(0.25, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.16);
            osc.start();
            osc.stop(ctx.currentTime + 0.16);
        } catch (e) {
            // Audio blocked or unsupported; silent fallback
        }
    };

    function initScannerApp() {
        const modalEl = document.getElementById('cameraScannerModal');
        if (!modalEl) return;

        // UI Elements inside modal
        const targetNameEl = document.getElementById('scannerTargetName');
        const statusBadgeEl = document.getElementById('scannerStatusBadge');
        const alertBox = document.getElementById('scannerAlert');
        const placeholder = document.getElementById('scannerLoadingPlaceholder');
        const laser = document.getElementById('scannerLaser');
        const cameraSelectWrapper = document.getElementById('scannerCameraSelectWrapper');
        const cameraSelect = document.getElementById('scannerCameraSelect');

        let html5QrCode = null;
        let isScanning = false;
        let currentTargetInput = null;
        let shouldAutoSubmit = false;
        let availableCameras = [];
        let activeCameraId = null;

        // Safe helper to get or create Bootstrap modal
        const getModalInstance = () => {
            if (typeof bootstrap !== 'undefined' && bootstrap.Modal) {
                return bootstrap.Modal.getOrCreateInstance(modalEl);
            }
            return null;
        };

        const showAlert = (message, type = 'warning') => {
            if (!alertBox) return;
            alertBox.className = `alert alert-${type} small mt-3 mb-0`;
            alertBox.innerHTML = `<i class="bi bi-info-circle-fill me-1"></i>${message}`;
            alertBox.style.display = 'block';
        };

        const hideAlert = () => {
            if (alertBox) {
                alertBox.style.display = 'none';
                alertBox.innerHTML = '';
            }
        };

        const setStatus = (html, isSuccess = false) => {
            if (!statusBadgeEl) return;
            if (isSuccess) {
                statusBadgeEl.className = 'badge bg-success-subtle text-success border border-success-subtle px-2 py-1';
            } else {
                statusBadgeEl.className = 'badge bg-light text-muted border px-2 py-1';
            }
            statusBadgeEl.innerHTML = html;
        };

        // Stop camera cleanly
        const stopCamera = async () => {
            if (html5QrCode) {
                try {
                    if (isScanning || html5QrCode.isScanning) {
                        await html5QrCode.stop();
                    }
                } catch (e) {
                    // Ignore stop error
                }
            }
            isScanning = false;
            if (laser) laser.style.display = 'none';
        };

        // Handle decoded text
        const handleScanSuccess = async (decodedText) => {
            playBeep();
            let rawValue = (decodedText || '').trim();

            // Handle any prefixed format like LIBRARY|00022
            if (rawValue.startsWith('LIBRARY|')) {
                rawValue = rawValue.split('|')[1]?.trim() || rawValue;
            }

            if (!rawValue) {
                showAlert('Scanned code was empty. Please try again.', 'warning');
                return;
            }

            setStatus(`<i class="bi bi-check-circle-fill text-success me-1"></i>Scanned: ${rawValue}`, true);
            if (laser) laser.style.display = 'none';

            await stopCamera();

            if (currentTargetInput) {
                currentTargetInput.value = rawValue;
                currentTargetInput.dispatchEvent(new Event('input', { bubbles: true }));
                currentTargetInput.dispatchEvent(new Event('change', { bubbles: true }));
            }

            // Close modal with smooth transition
            setTimeout(() => {
                const modal = getModalInstance();
                if (modal) {
                    modal.hide();
                }

                // If auto-submit is desired and parent form exists
                if (shouldAutoSubmit && currentTargetInput && currentTargetInput.form) {
                    setTimeout(() => {
                        if (typeof currentTargetInput.form.requestSubmit === 'function') {
                            currentTargetInput.form.requestSubmit();
                        } else {
                            currentTargetInput.form.submit();
                        }
                    }, 250);
                } else if (currentTargetInput) {
                    currentTargetInput.focus();
                }
            }, 350);
        };

        // Start scanning with a specific camera ID
        const startScanner = async (cameraId) => {
            if (typeof Html5Qrcode === 'undefined') {
                showAlert('Scanner library not loaded. Please refresh the page.', 'danger');
                return;
            }

            if (!html5QrCode) {
                html5QrCode = new Html5Qrcode('modal-qr-reader', { verbose: false });
            }

            if (isScanning) {
                await stopCamera();
            }

            if (placeholder) placeholder.style.display = 'flex';
            if (laser) laser.style.display = 'none';
            setStatus('<span class="spinner-grow spinner-grow-sm text-primary me-1 align-middle"></span>Starting camera...');
            hideAlert();

            const qrboxFunction = (viewfinderWidth, viewfinderHeight) => {
                const minEdge = Math.min(viewfinderWidth, viewfinderHeight);
                const edge = Math.max(160, Math.floor(minEdge * 0.72));
                return { width: edge, height: edge };
            };

            const config = {
                fps: 15,
                qrbox: qrboxFunction,
                aspectRatio: 1.0,
            };

            try {
                activeCameraId = cameraId;
                await html5QrCode.start(
                    cameraId,
                    config,
                    handleScanSuccess,
                    () => {} // silent on frame errors
                );

                isScanning = true;
                if (placeholder) placeholder.style.display = 'none';
                if (laser) laser.style.display = 'block';
                setStatus('<i class="bi bi-circle-fill text-success me-1 small"></i>Active — Scanning');
            } catch (err) {
                if (placeholder) placeholder.style.display = 'none';
                if (laser) laser.style.display = 'none';
                isScanning = false;

                // Fallback attempt: if device ID failed, try user facing camera
                if (cameraId !== 'user-facing-fallback') {
                    try {
                        await html5QrCode.start(
                            { facingMode: 'user' },
                            config,
                            handleScanSuccess,
                            () => {}
                        );
                        isScanning = true;
                        if (laser) laser.style.display = 'block';
                        setStatus('<i class="bi bi-circle-fill text-success me-1 small"></i>Active — Front Camera');
                        return;
                    } catch (e) {
                        // Both failed
                    }
                }

                showAlert(
                    'Camera access unavailable or permission denied (' + (err.message || 'Device blocked') + '). Please ensure your webcam is connected and browser permission is allowed.',
                    'danger'
                );
                setStatus('<span class="text-danger"><i class="bi bi-camera-video-off me-1"></i>Camera error</span>');
            }
        };

        // Query cameras and pick best match
        const initializeCameras = async () => {
            if (typeof Html5Qrcode === 'undefined') {
                showAlert('Html5Qrcode library not detected.', 'danger');
                return;
            }

            try {
                setStatus('<span class="spinner-grow spinner-grow-sm text-primary me-1 align-middle"></span>Detecting cameras...');
                const devices = await Html5Qrcode.getCameras();
                availableCameras = devices || [];

                if (availableCameras.length > 0) {
                    // Populate camera select
                    if (cameraSelect) {
                        cameraSelect.innerHTML = '';
                        availableCameras.forEach((dev, idx) => {
                            const opt = document.createElement('option');
                            opt.value = dev.id;
                            opt.textContent = dev.label || `Camera ${idx + 1}`;
                            cameraSelect.appendChild(opt);
                        });

                        if (availableCameras.length > 1 && cameraSelectWrapper) {
                            cameraSelectWrapper.style.display = 'block';
                        } else if (cameraSelectWrapper) {
                            cameraSelectWrapper.style.display = 'none';
                        }
                    }

                    // Select rear/environment camera on phones, or first camera on laptop
                    let chosenId = availableCameras[0].id;
                    for (const dev of availableCameras) {
                        const label = (dev.label || '').toLowerCase();
                        if (label.includes('back') || label.includes('rear') || label.includes('environment')) {
                            chosenId = dev.id;
                            if (cameraSelect) cameraSelect.value = dev.id;
                            break;
                        }
                    }

                    await startScanner(chosenId);
                } else {
                    // No cameras enumerated; try direct facingMode
                    await startScanner({ facingMode: 'user' });
                }
            } catch (err) {
                showAlert(
                    'Could not access camera (' + (err.message || 'Permission denied') + '). Please grant camera permission in your browser.',
                    'danger'
                );
                setStatus('<span class="text-danger">Permission required</span>');
            }
        };

        // Camera select change listener
        if (cameraSelect) {
            cameraSelect.addEventListener('change', async () => {
                const newId = cameraSelect.value;
                if (newId && newId !== activeCameraId) {
                    await startScanner(newId);
                }
            });
        }

        // Modal lifecycle events
        modalEl.addEventListener('shown.bs.modal', () => {
            initializeCameras();
        });

        modalEl.addEventListener('hidden.bs.modal', async () => {
            await stopCamera();
            if (html5QrCode) {
                try {
                    html5QrCode.clear();
                } catch (e) {}
            }
            hideAlert();

            if (currentTargetInput && !shouldAutoSubmit) {
                currentTargetInput.focus();
            }
        });

        // Attach click listener to all buttons with data-barcode-scan
        const scanButtons = document.querySelectorAll('[data-barcode-scan]');
        scanButtons.forEach((btn) => {
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                const targetId = btn.dataset.target;
                currentTargetInput = document.getElementById(targetId);

                if (!currentTargetInput) {
                    console.error('Target input not found for ID:', targetId);
                    return;
                }

                // Check auto-submit configuration
                shouldAutoSubmit = (currentTargetInput.dataset.scanSubmit === 'true') || (btn.dataset.scanSubmit === 'true');

                // Determine display name for target
                const friendlyName = btn.dataset.targetName ||
                    currentTargetInput.getAttribute('placeholder') ||
                    targetId.replace(/[-_]/g, ' ');

                if (targetNameEl) {
                    targetNameEl.textContent = friendlyName;
                }

                // Open modal
                const modal = getModalInstance();
                if (modal) {
                    modal.show();
                } else {
                    alert('Bootstrap modal failed to open. Please verify scripts are loaded.');
                }
            });
        });
    }

    // Ensure DOM is ready
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initScannerApp);
    } else {
        initScannerApp();
    }
})();
