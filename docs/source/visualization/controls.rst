Controls Cheat Sheet
====================

This page lists every keyboard, mouse and gamepad control in the Biologger Simulator viewer,
and the HTTP routes that an agent or script can call for the same actions. Keys act while
the viewport has focus. The camera is either **free** (standard Omniverse navigation) or
**attached** to the active animal. An attached camera orbits the animal. It keeps a fixed
angle and distance on the animal and moves with it, but does not turn with the animal's
heading. ``K`` attaches and frees the camera.

There is no chase view (a camera that turns with the animal's heading). A swordfish yaws
and rolls through each tail stroke, so a heading-locked camera would swing with every
stroke. The orbit view holds steady and shows the swimming motion instead.

The camera and its controls come from the shared ``lhzn.vantagekit`` Kit extension
(``lhzn-io/vantagekit``), which other lhzn viewers use too. The HUD's first lines name
the current view and its buttons.

HUD
---

The HUD is one translucent column in the top left corner of the viewport. The HUD is drawn
inside the viewport, so it moves and resizes with the viewport. Mouse drags pass through the
HUD's readouts, so you can orbit the camera over them. Only the HUD's headers and controls
take clicks.

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Part
     - Contents
   * - Header
     - The camera view (FREE, or ORBIT and the animal) with its buttons, and the frame
       rate. Click it to collapse the readouts to one line: time, depth and the clearance
       above the seafloor.
   * - Clock
     - The time of the drawn pose in large type (``T+ 9:52:10``), counted from the release
       (the start fix, or without a georeference, the first sample received). Below the
       time: the record date and time (UTC), and the animal's position in decimal degrees,
       from the georeference origin (``--`` until a georeference arrives).
   * - ANIMAL
     - Name; depth, the seafloor under the animal and the clearance (orange when the animal is
       below the floor, which means its position is wrong); speed, horizontal and vertical;
       roll, pitch and heading; ODBA and VeDBA.
   * - MOTION
     - Pitch and heading of the path, and the attack angle and sideslip between the body
       and the path.
   * - STREAM
     - Connection, sample rate, and LIVE or REPLAY.
   * - CONTROLS
     - Collapsed at first. VIEW (follow animal, trail, automatic trail width, trail as
       overlay, uncertainty band, vertical exaggeration), SCENE (seafloor detail texture,
       DEM tiles), PLAYBACK (live or timeline mode, the Timeline window, clear tracks, reset
       scene), and a
       collapsed ADVANCED section (ZMQ address, model alignment offsets, safe mode, debug
       vectors).

The Biologger HUD item in the Window menu shows and hides the HUD. The viewport's own
toolbar and its stats overlay are hidden at startup (the HUD header shows the frame rate).
Kit's ``F7`` brings them back.

Timeline Strip
--------------

A strip along the bottom of the viewport plots the whole record received so far, like the
studio strip in biologger-portal. Each series is a band per pixel column, from the lowest to
the highest value in that column, so dives and bursts of effort show at any record length.
Depth is drawn downward, like a dive profile. The strip shows and hides with the HUD.

*  **Scrub**: click or drag on the plot. The viewer switches to timeline mode and shows that
   moment at once. The strip sets the viewer's replay time, not Kit's timeline, which
   re-syncs the stage on every move (about 2.4 s with the 30 m DEM).
*  **Play** and the speed button (1x, 10x, 60x, 600x) replay from the playhead.
*  **Series**: the colored buttons show or hide depth, ODBA, speed (over 1 s), pitch and
   roll, each on its own vertical scale.
*  The readout beside them gives the playhead's time and the shown series' values there.

In timeline mode the HUD's readouts are those of the sample at the replay time. Speeds are
then measured over the preceding second of track, as the strip's speed series is, and VeDBA
shows ``--`` (the viewer does not keep it per sample).

To scrub a whole record, send it first: ``python -m biologger_sim --config ... --uncork``
streams it as fast as the viewer can take it (4 million samples in about 6 minutes, with
the viewer busy meanwhile). Agent API requests made while it loads can time out.

Any Mode
--------

.. list-table::
   :header-rows: 1
   :widths: 30 22 18 30

   * - Action
     - Keyboard
     - Gamepad
     - Notes
   * - Attach the camera to the animal, or free it
     - ``K``
     - ``X``
     - The HUD's Follow animal box does the same.
   * - Previous / next animal
     - ``[`` / ``]``
     - ``LB`` / ``RB``
     - Cycles through every streamed animal. An attached camera moves to the new animal.
   * - Select animal 1 to 5
     - ``1`` to ``5``
     -
     - Number keys or numpad, in stream order.
   * - Vertical exaggeration up / down
     - ``V`` / ``Shift+V``
     -
     - Steps through 1x, 2x, 3x, 5x and 10x. The current factor is shown in the HUD.
   * - Seafloor detail texture on / off
     - ``T``
     -
     - Decorative; off by default.
   * - Show / hide the Stage window
     - ``F5``
     -
     -
   * - Show / hide the Timeline window
     - ``F6``
     -
     -
   * - Reset window layout
     - ``Ctrl+1``
     -
     - Restores the default panel layout.
   * - Quick save / quick load layout
     - ``Ctrl+7`` / ``Ctrl+8``
     -
     -
   * - Show / hide the HUD
     -
     -
     - Window menu, Biologger HUD (no key). See HUD above.

Attached Camera
---------------

.. list-table::
   :header-rows: 1
   :widths: 30 22 18 30

   * - Action
     - Keyboard / mouse
     - Gamepad
     - Notes
   * - Orbit around the animal
     - Left mouse drag
     - Right stick
     -
   * - Closer / farther
     - Scroll wheel
     - Right / left trigger
     - From 1 m to 5 km.
   * - Back to the default view behind the animal
     - ``Home``
     - ``A``
     - 15 m behind and 3 m above the animal, along its heading at that moment.

While the camera is attached, Kit's own navigation is locked, so right-drag and ``W``
``A`` ``S`` ``D`` do nothing until the camera is freed.

Free Fly
--------

Standard Omniverse viewport navigation applies:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Action
     - Input
   * - Fly
     - Hold right mouse button, then ``W`` ``A`` ``S`` ``D`` (``Q`` / ``E`` down / up)
   * - Look around
     - Right mouse button drag
   * - Orbit
     - ``Alt`` + left mouse button drag
   * - Pan
     - Middle mouse button drag
   * - Zoom
     - Scroll wheel
   * - Frame the selection
     - ``F``
   * - Fly with a gamepad
     - Kit's native gamepad navigation (sticks)

In Free Fly, ``W`` ``A`` ``S`` ``D`` do nothing on their own, because Kit moves the camera
only while the right mouse button is held. Fly speed is Kit's own camera speed setting,
which suits building-sized scenes. Across a deployment tens of kilometers wide, fly mode is
slow. Orbiting (``Alt`` + left drag) and the scroll wheel cover distance faster.

In Free Fly, cycling animals selects the new animal without moving the camera. ``F`` then
frames the new animal, and ``K`` attaches the camera to it.

Trail Width
-----------

The trail is drawn as a tube. While the camera is attached, the tube is 5 cm wide, which
suits close views of the animal. With a free camera and **Auto Trail Width** checked in the
HUD (the default), the width follows the camera's distance to the nearest point of the
trail. The tube then stays about 4 pixels across on screen. Its width changes only in steps
(powers of two from 5 cm, up to 100 m), so the trail is not redrawn on every camera move.
Setting a width by hand through ``/agent/trail`` turns the automatic width off until the box
is checked again.

The trail averages position and ODBA over each tube width of track. A wide overview trail
therefore shows the mean path and mean effort; detail finer than the tube needs a closer
view.

Trail as Overlay
----------------

**Trail as overlay** in the HUD's VIEW section (checked by default) draws each trail as a
2-pixel screen-space line instead of tubes, up to the animal, and hides the tubes. The
line has one point per 25 s of track, at the mean position and colored by the mean ODBA
over those 25 s. Where 25 s of track spans 6 pixels or more at the animal, a stretch of
15 minutes either side of the animal is drawn at one point per 2 s (the tube's own
averaging), joined by a Catmull-Rom spline as the tube is; it returns to 25 s points below
4 pixels. The line is not depth-tested (terrain does not hide it) and does not appear in
``/agent/capture`` images.

So that it does not cross the animal, the line stops short of the animal's tag point by
the model's reach from the tag point to its far end (2.2 m for the swordfish). While the
animal moves, the line stops a further 0.25 s of its on-screen motion short, since the
renderer shows the animal a few frames after the line is drawn.

Unchecking the box shows the tubes again. The box mirrors the setting
``/exts/whoimpg.biologger.subscriber/look/trailOverlay``, which ``POST /agent/settings``
can also set.

Vertical Exaggeration
---------------------

Exaggeration stretches the scene vertically about sea level: the seafloor, the position
uncertainty band, the trails and the animals' depths. The animal models keep their true
shape and orientation. The seafloor's baked hillshade comes from the true slopes, while
the live lighting follows the stretched geometry. At any factor above 1x, dive angles and
slopes look steeper than they are. Check the factor in the HUD before you measure angles
from the view.

Agent and Script Routes
-----------------------

The same controls are available over HTTP on the viewer's services port (``8011``, bound
to ``127.0.0.1``):

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Route
     - Effect
   * - ``POST /agent/follow {"enabled": true}``
     - Orbit the active animal, or free the camera.
   * - ``POST /agent/camera {"mode": "orbit"}``
     - Set the view (``free`` or ``orbit``). ``{"home": true}`` returns the camera behind
       the animal, and ``{"orbit_deg": [30, 0, 1]}`` steps the orbit. ``GET /agent/camera``
       returns the rig's state.
   * - ``POST /agent/animal {"eid": 0}``
     - Make an animal the active one.
   * - ``POST /agent/exaggeration {"factor": 3}``
     - Vertical exaggeration, 1 to 20.
   * - ``POST /agent/trail {"width_cm": 3000}``
     - Fixed trail width (turns the automatic width off).
   * - ``POST /agent/trail {"auto": true}``
     - Return to the automatic trail width.
   * - ``GET /agent/animals``
     - Streamed animals, with samples received, gaps and an estimate of samples missing
       (a check that a fast replay arrived complete).
   * - ``POST /agent/layers {"uncertainty": false}``
     - Show or hide the position uncertainty band (the HUD's Position uncertainty band box).
   * - ``POST /agent/time {"seconds": 3600}`` or ``{"deepest": true}``
     - Move the replay head to a time (seconds from the session start) or to the active
       animal's deepest sample. Returns the animal's depth and scene position there.
   * - ``POST /agent/view {"eye": [...], "target": [...]}``
     - Place the camera (scene centimeters, Y up). Frees an attached camera first.
   * - ``POST /agent/hud {"controls": true}``
     - Open the HUD's controls (``"advanced"`` its ADVANCED section), collapse the readouts
       (``"collapsed"``) or hide it (``"visible": false``).
   * - ``POST /agent/capture {"name": "shot.png"}``
     - Save the viewport to the capture folder, without the selection outline
       (``"clean": false`` keeps it).

The full route list is in the ``agent_control`` module docstring.
