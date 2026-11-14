model ElectricalExample
  Modelica.Electrical.Analog.Basic.Resistor resistor(R = 20)  annotation(
    Placement(transformation(origin = {42, -8}, extent = {{-10, -10}, {10, 10}}, rotation = -90)));
  Modelica.Electrical.Analog.Basic.Inductor inductor(L = 10)  annotation(
    Placement(transformation(origin = {0, 32}, extent = {{-10, -10}, {10, 10}})));
  Modelica.Electrical.Analog.Basic.Capacitor capacitor(C = 100)  annotation(
    Placement(transformation(origin = {4, -54}, extent = {{-10, -10}, {10, 10}}, rotation = 180)));
  Modelica.Electrical.Analog.Sources.StepVoltage stepVoltage(V = 24)  annotation(
    Placement(transformation(origin = {-48, -10}, extent = {{-10, -10}, {10, 10}}, rotation = -90)));
  Modelica.Electrical.Analog.Basic.Ground ground annotation(
    Placement(transformation(origin = {-48, -78}, extent = {{-10, -10}, {10, 10}})));
equation
  connect(stepVoltage.p, inductor.p) annotation(
    Line(points = {{-48, 0}, {-48, 32}, {-10, 32}}, color = {0, 0, 255}));
  connect(inductor.n, resistor.p) annotation(
    Line(points = {{10, 32}, {42, 32}, {42, 2}}, color = {0, 0, 255}));
  connect(resistor.n, capacitor.p) annotation(
    Line(points = {{42, -18}, {42, -54}, {14, -54}}, color = {0, 0, 255}));
  connect(capacitor.n, stepVoltage.n) annotation(
    Line(points = {{-6, -54}, {-48, -54}, {-48, -20}}, color = {0, 0, 255}));
  connect(ground.p, stepVoltage.n) annotation(
    Line(points = {{-48, -68}, {-48, -20}}, color = {0, 0, 255}));

annotation(
    uses(Modelica(version = "4.1.0")));
end ElectricalExample;