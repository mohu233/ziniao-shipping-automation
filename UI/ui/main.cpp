#include "mainwindow.h"

#include <QApplication>
#include <QIcon>

int main(int argc, char *argv[])
{
    QApplication app(argc, argv);
    app.setOrganizationName(QStringLiteral("ShipmentWorkbench"));
    app.setApplicationName(QStringLiteral("ShipmentWorkbench"));
    app.setWindowIcon(QIcon(QStringLiteral(":/app/shipping-workbench.png")));

    MainWindow window;
    window.show();
    return app.exec();
}
