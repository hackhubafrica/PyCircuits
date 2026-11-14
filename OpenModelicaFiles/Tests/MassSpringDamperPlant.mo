model MassSpringDamperPlant
  Modelica.Mechanics.Translational.Sources.Force force(useSupport = false)  annotation(
    Placement(transformation(origin = {44, -6}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Mechanics.Translational.Components.Mass mass(m = 1)  annotation(
    Placement(transformation(origin = {86, -6}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Mechanics.Translational.Components.Damper damper(d = 5)  annotation(
    Placement(transformation(origin = {168, 16}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Mechanics.Translational.Components.Spring spring(c = 100)  annotation(
    Placement(transformation(origin = {180, -30}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Blocks.Sources.Step step(height = 10)  annotation(
    Placement(transformation(origin = {-94, -6}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Mechanics.Translational.Components.Fixed fixed annotation(
    Placement(transformation(origin = {198, -4}, extent = {{-10, -10}, {10, 10}}, rotation = 90)));
  Modelica.Blocks.Continuous.PID PID(k = 150, Ti = 0.5, Td = 0.05)  annotation(
    Placement(transformation(origin = {-8, -6}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Blocks.Math.Feedback feedback1 annotation(
    Placement(transformation(origin = {-50, -6}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Mechanics.Translational.Sensors.PositionSensor positionSensor annotation(
    Placement(transformation(origin = {116, -48}, extent = {{-10, -10}, {10, 10}}, rotation = -90)));
equation
  connect(force.flange, mass.flange_a) annotation(
    Line(points = {{54, -6}, {76, -6}}, color = {0, 127, 0}));
  connect(damper.flange_b, fixed.flange) annotation(
    Line(points = {{178, 16}, {198, 16}, {198, -4}}, color = {0, 127, 0}));
  connect(spring.flange_b, fixed.flange) annotation(
    Line(points = {{190, -30}, {198, -30}, {198, -4}}, color = {0, 127, 0}));
  connect(PID.y, force.f) annotation(
    Line(points = {{3, -6}, {32, -6}}, color = {0, 0, 127}));
  connect(step.y, feedback1.u1) annotation(
    Line(points = {{-83, -6}, {-58, -6}}, color = {0, 0, 127}));
  connect(feedback1.y, PID.u) annotation(
    Line(points = {{-41, -6}, {-20, -6}}, color = {0, 0, 127}));
  connect(positionSensor.s, feedback1.u2) annotation(
    Line(points = {{116, -59}, {-50, -59}, {-50, -14}}, color = {0, 0, 127}));
  connect(mass.flange_b, positionSensor.flange) annotation(
    Line(points = {{96, -6}, {116, -6}, {116, -38}}, color = {0, 127, 0}));
  connect(mass.flange_b, damper.flange_a) annotation(
    Line(points = {{96, -6}, {158, -6}, {158, 16}}, color = {0, 127, 0}));
  connect(mass.flange_b, spring.flange_a) annotation(
    Line(points = {{96, -6}, {170, -6}, {170, -30}}, color = {0, 127, 0}));
  annotation(
    uses(Modelica(version = "4.1.0")));
end MassSpringDamperPlant;