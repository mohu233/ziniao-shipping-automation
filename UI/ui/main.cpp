#include "mainwindow.h"

#include <QApplication>

int main(int argc, char *argv[])
{
    QApplication app(argc, argv);
    app.setOrganizationName(QStringLiteral("ShipmentWorkbench"));
    app.setApplicationName(QStringLiteral("ShipmentWorkbench"));

    MainWindow window;
    window.show();
    return app.exec();
}
