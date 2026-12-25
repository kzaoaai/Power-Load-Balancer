# Power Load Balancer

A Home Assistant custom integration to prevent exceeding your household's power budget by automatically turning off less critical appliances based on real-time power consumption.

## Features

-   Monitors the total house power consumption from a main sensor.
-   Compares current usage against a configured power budget.
-   Automatically turns off pre-defined controllable appliances when the budget is exceeded.
-   **Appliances as subentries**: each appliance is its own item on the integration page, with **Add appliance**, edit and delete there, instead of a list edited through the options.
-   **Per-appliance entities on the appliance's own device**: a **PLB enable** switch, and two diagnostic entities: a **PLB learned draw** sensor and a **PLB shed** indicator (with why and since when). The PLB prefix tells them apart from the appliance's own entities. They appear on the device page of the appliance itself (the water heater, the smart plug); an appliance with no device falls back to the device of its power sensor, and failing that the entities are named after the appliance.
-   **Seasonal appliances**: switch an appliance's **PLB enable** off and it is not watched, shed, restored or learned, and raises no repairs; its settings and learned draw are kept. One the balancer is holding off is given back first. The switch can be flipped from a dashboard or an automation.
-   Prioritize which appliances to turn off based on configured importance levels.
-   Optional "assumed power on" value for appliances to react quickly to potential overloads before sensor data updates.
-   Provides a control switch entity to easily enable or disable the load balancing function.
-   Includes a sensor entity to log balancing events (e.g., which appliance was turned off and why).
-   **Sustained-load shedding**: sheds one appliance at a time once the load has stayed above a set percentage of the budget for a set time, on apparent power (VA) as well as watts.
-   **Battery protection** (optional): for a house that can run on a battery. Under **Configure**, the **Battery protection** page takes the battery's level sensor and, with a variable budget, the states of its source entity in which a grid or a generator carries the house. Switching it on adds a **Battery cutoff** slider (5 to 95 %, starting at 20 %) and a **Battery protection** switch to the balancer's device; both act at once, with no reload. Once the level has stayed at or below the cutoff for 60 seconds while no supply carries the house, every balanced appliance that is on is turned off, and a turn-on by hand is refused. They stay off until a supply carries the house again or the battery is 5 points above the cutoff, and then come back as after any shed. While the battery stays at or below the cutoff, the balancer looks again every minute and turns off anything it finds on; an appliance that will not turn off is tried again after ever longer gaps, and reported as a problem once. A hold survives a restart, and a reading that is unknown, unavailable or outside 0 to 100 changes nothing. Keep the cutoff above the level at which the inverter shuts down and below the level at which it calls for a supply by itself.
-   **Measure in amps** (optional): for a supply limited by breakers, the main meter and every budget can be in amps. Each appliance's watts become amps at the voltage it gets, by its load type: a resistive heater draws less current in a voltage sag, a constant-power load more. An appliance can also be sized by the rated current on its label, or read from its own current sensor while its watts show it running.
-   **Water heaters**: `water_heater` entities are supported; a `generic_water_heater` tank is shed through that integration's own shed and release services, so the shed is not mistaken for a manual change.
-   **Restart-safe**: what the balancer has shed, and the mode to give back, is saved and taken back after a restart or reload.
-   **Fixed or variable budget**: in the main settings, the budget is either one figure or variable. A variable budget follows another entity (a sensor, select or input select, for example one naming the supply carrying the house), picked on the next page together with a budget per state. Once the entity is picked, that page offers a field for every state the entity declares, was seen reporting in the last 30 days, or reports now, and states can be added by hand. A lower budget applies at once; a higher one after a configurable delay. A state left blank keeps the current budget.
-   **Spaced restores**: appliances come back one at a time, 30 s apart. A restored appliance's expected draw stays reserved until its own sensor shows it drawing, or for up to 150 s, so a water heater that is held back by its own stagger or already at temperature is not counted as free headroom.
-   **Learned power draw**: when an appliance's sensor cannot say what it would draw (it is off, shed, or slow to report), the balancer uses what it has learned from that sensor while the appliance ran: the 95th percentile of its recent running readings, so a water heater that steps between two levels is sized on the higher one. Each appliance can instead use a fixed value ("Power draw" in its settings). An appliance waiting to come back is sized on what it drew when it was shed, or on its learned draw or rated current where it is set to use one and that is higher. A fixed value counts the same way for a constant-power load (an inverter AC climbs back to it); for any other load it only stands in when the appliance was not measured running. Appliances set up with a nameplate value before this option existed keep it as a fixed value.
-   **Why it is off**: each appliance waiting to be restored is listed on the pending-actions sensor with why it was shed, when, the headroom it needs, and what it is waiting for.
-   **Pending actions sensor**: shows what the balancer is about to shed or restore, and when.
-   **Notifications**: a delivery channel per event category (shed, restore, budget, problem). One of the problems it reports is a house over its budget for 30 seconds with nothing left to shed: once per overload, so you can switch something off by hand.
-   **Custom Services**: Enhanced `turn_on_appliance` and `turn_off_appliance` services with proper logging attribution.
-   **Enhanced Logging**: Track all balancing actions with detailed event logs and clear attribution in HA logs.

## Prerequisites

Before installing, ensure you have:

-   Home Assistant. The current development environment targets **Home Assistant 2026.11.0** on **Python 3.14.2 or later**.
-   Power sensors integrated into Home Assistant that provide real-time power consumption (in Watts).
-   Controllable switch, light, climate, water_heater, or media_player entities integrated into Home Assistant for the appliances you want to manage.
-   Use the built-in **Marketplace** on Home Assistant **2026.11 or later**, or **HACS (Home Assistant Community Store)** on earlier Home Assistant versions, for installation and updates.

## Installation

### Via Marketplace (Home Assistant 2026.11 or later)

Home Assistant 2026.11 includes the [Marketplace](https://www.home-assistant.io/integrations/marketplace/), which replaces HACS. No separate store installation is needed.

1.  As an administrator, open **Settings -> Marketplace** and accept the community-content notice when prompted.
2.  Search for "Power Load Balancer". If it is not listed, select **Add from link** in the upper-right corner and enter `https://github.com/kzaoaai/Power-Load-Balancer`.
3.  Connect your GitHub account if prompted. If asked for a content type, select **Integration**, then select **Add**.
4.  Open the repository page and select **Install**, review the version, and confirm.
5.  Follow any restart prompt, then continue with [Configuration](#configuration).

If you already installed the integration through HACS, Home Assistant migrates the installation, custom repository, and update entities automatically when you upgrade to 2026.11. You do not need to reinstall it. Existing HACS repository buttons also open the Marketplace. Updates appear under **Settings -> Updates**; restart Home Assistant after updating the integration when prompted. See the [official migration notes](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs).

### Via HACS (Home Assistant versions before 2026.11)

For older Home Assistant installations, use HACS and select a release compatible with your Home Assistant version. HACS is replaced by the built-in Marketplace on 2026.11 and later.

[![Open this repository in HACS or Marketplace](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kzaoaai&repository=Power-Load-Balancer&category=integration)

1.  In Home Assistant, navigate to **HACS -> Integrations**.
2.  Click the three dots in the top right corner and select **"Custom repositories"**.
3.  Add this URL `https://github.com/kzaoaai/Power-Load-Balancer`.
4.  Select the category **"Integration"**.
5.  Click **"Add"**.
6.  Search for "Power Load Balancer" in the HACS Integrations list.
7.  Click on the integration, then click **"Download"**.
8.  Restart Home Assistant.

## Configuration

The power budget is in the same unit as the main power sensor: watts for a W sensor, volt-amperes for a VA (apparent power) sensor. With **Measure in: Current (A)** on the main settings, the main sensor measures current and every budget is in amps; an optional voltage sensor (the voltage the appliances get) and a fallback voltage turn appliance watts into amps. Switching the unit converts the stored budgets at 230 V and shows the page again to check them.

After installation (and a restart if requested):

1.  In Home Assistant, go to **Settings -> Devices & Services**.
2.  Click the orange **"+ ADD INTEGRATION"** button.
3.  Search for "Power Load Balancer".
4.  Choose the **Main Power Sensor** (the total house consumption) and the **Power budget**, fixed or following another entity, set slightly below your actual limit. Optionally adjust the cooldown and sustained-load settings.
5.  On the integration page, select **Add appliance** for each appliance the balancer may switch off:
    *   the **Power Sensor** that measures it, and the **Controllable Appliance** (switch, light, climate, water_heater or media_player);
    *   its **Importance**: the lowest is shed first and restored last, 10 is kept on longest; equal importance keeps the order the appliances were added in;
    *   its **Power draw**: learned from its sensor (the default), a fixed value in watts, or its rated current in amps;
    *   when measuring in amps: its **Load type** (resistive or constant power) and optionally its own **Current sensor**;
    *   optionally a name and its own cooldown (the **Appliances and shed order** table shows each appliance's cooldown, its own in bold).
6.  Each appliance's row has edit and delete; notifications and the main settings are under **Configure** on the balancer itself, where **Appliances and shed order** lists every appliance in the order it is shed, with an importance box for each: change them to reorder the appliances side by side, and **Save** applies every change with a single reload.

Upgrading from 1.x moves the configured appliances into subentries automatically, all with balancing on. The move is one-way: going back to a 1.x release afterwards finds no appliances.

## Usage

Once configured, the integration will automatically monitor your power usage and trigger balancing actions when the budget is exceeded and balancing is enabled.

-   **Event Log Sensor:** A sensor entity named `sensor.power_load_balancer_event_log` (or similar) will be created. The state will show the last balancing action, and the `events` attribute will contain a list of recent balancing events (e.g., when appliances were turned off).

### Custom Services

The integration provides two enhanced services with better logging attribution:

-   **`power_load_balancer.turn_off_appliance`**: Turn off an appliance with custom reason logging
-   **`power_load_balancer.turn_on_appliance`**: Turn on an appliance with custom reason logging


These services provide enhanced logging in Home Assistant's logbook and logs, making it easy to track all power management actions. These actions are not supposed to be used directly by the user but are used by the integration itself to manage appliances based on power budget constraints.

## Troubleshooting

-   **Balancing Not Happening:**
    *   Verify that your power sensors are reporting data correctly.
    *   Check the Home Assistant logs for any errors related to `power_load_balancer`.
    *   Check the "Power Load Balancer Log" sensor for any error messages or indications of actions taken.
    *   Ensure the configured main power sensor and monitored sensors are reporting in Watts.
-   **Appliance Not Turning Off:**
    *   Verify the correct controllable appliance entity is selected in the configuration.
    *   Check if the appliance was already turned off by the balancer (it won't try to turn it off again).

## Contributing

Contributions are welcome! If you find a bug or have an idea for a new feature, please open an issue or submit a pull request on the GitHub repository.

### To get started with development:
1.  Fork the repository and clone it to your local machine.
2.  Create a new branch for your feature or bug fix.
3.  Use Python 3.14.2 or later and install the pinned development dependencies with `./scripts/setup` (or `uv pip install -r requirements.txt` in a virtual environment).
4.  Make sure to use the provided `configuration.yaml` since it contains necessary template sensors for testing and make sure to include the `template_climate` custom component since its needed for a custom template hvac.
5.  Test your changes thoroughly.
6.  Commit your changes with clear messages and push to your fork.
7.  Open a pull request against the main repository with a clear description of your changes.

## Planned Features
- [ ] Support for solar energy in calculation

## License

This project is licensed under the [MIT License](LICENSE) - see the LICENSE file for details.

---

**Disclaimer:** This is a custom component and is not officially endorsed or supported by the Home Assistant team. Use at your own risk. Ensure your electrical wiring and appliances are suitable for this type of automation.


