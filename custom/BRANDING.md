# FlyCam branding assets

## Delivery edition

Working product name: **FlyCam Delivery**. Descriptor: **Drone Delivery Platform**.
The Windows binary is `FlyCam-Delivery.exe`; the CI artifact is
`FlyCam-Delivery-Windows-x64`. Partner names/logos are not embedded in the product.
Original upstream component attributions and license notices are preserved.

The fullscreen splash keeps its 2.5-second minimum and main-window handoff.

## FlyCam

`res/Images/flycam_logo.png` was extracted without redrawing from the Word 97-2003
file supplied by the user (`FlyCam Logo .doc`). The source image is a transparent
438 x 187 PNG.

The application, dispatcher dashboard, installer and Windows icon use only this
FlyCam mark.

`src/FlyCamSplashScreen.cc` displays the same mark together with the full
product name while the desktop application initializes. It uses a raster Qt
window so it does not initialize the QML graphics engine prematurely. The
splash screen contains no university name or logo.
