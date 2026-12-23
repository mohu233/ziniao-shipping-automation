#ifndef PYTHONRUNTIME_H
#define PYTHONRUNTIME_H

#include <QStringList>

inline QStringList pythonCommand(const QStringList &arguments)
{
    QStringList command{QStringLiteral("-B"), QStringLiteral("-u"), QStringLiteral("-X"), QStringLiteral("utf8")};
    if (!arguments.isEmpty() && !arguments.constFirst().startsWith(QLatin1Char('-'))) {
        // Embedded Python isolates sys.path. Load sibling modules from the selected workspace.
        command.append(QStringLiteral("-c"));
        command.append(QStringLiteral(
            "import os, runpy, sys\n"
            "sys.argv.pop(0)\n"
            "sys.path.insert(0, os.getcwd())\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')"));
    }
    command.append(arguments);
    return command;
}

#endif
